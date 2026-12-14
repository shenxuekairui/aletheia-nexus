"""R3 deterministic regressions for R4 browser selection/native save, Fake-IP scope, and WO-06/WO-08 recovery."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus import cli
from aletheia_nexus.acquire.access.browser_engine import installer, runtime, viewer
from aletheia_nexus.acquire.access.browser_engine.launcher import (
    NormalBrowserError,
    ProfileLease,
)
from aletheia_nexus.acquire.access.browser_engine.streaming import (
    BrowserStreamBlockedError,
    stream_browser_file,
)
from aletheia_nexus.acquire.access.security import validate_browser_network_url
from aletheia_nexus.acquire.fulltext.exceptions import AcquisitionUnsafeUrlError
from aletheia_nexus.acquire.fulltext.safety import validate_safe_url
from aletheia_nexus.content.gate import validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.core.models import PaperMetadata
from aletheia_nexus.services import standalone_supplements as standalone_mod
from aletheia_nexus.services import supplement_figshare as figshare_mod
from aletheia_nexus.services import supplements as supplements_mod
from aletheia_nexus.services import supplements_browser as sb_mod
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.services.supplement_markup import SupplementMarkup
from aletheia_nexus.workbench.acquisition_labels import (
    PARAMETER_HELP,
    PARAMETER_LABELS,
)


def _make_pdf_bytes(*, encrypt_password: str | None = None, pages: int = 1) -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if encrypt_password is not None:
        writer.encrypt(encrypt_password)
    writer.write(buf)
    return buf.getvalue()


def _bmff_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _valid_rar5_bytes() -> bytes:
    def vint(value: int) -> bytes:
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                return bytes(out)

    def block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = vint(head_type) + vint(flags) + payload
        crc_region = vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    return b"Rar!\x1a\x07\x01\x00" + block(1, 0, b"\x00") + block(5, 0)


# ---------------------------------------------------------------------------
# 1. R4 Browser Selection & Edge Non-Focus-Stealing Background Save
# ---------------------------------------------------------------------------


def test_installed_browser_candidates_prefers_chrome_over_edge_and_falls_back_to_edge(
    monkeypatch, tmp_path
):
    channels = [ch for ch, _ in runtime.installed_browser_candidates()]
    assert channels.index("chrome") < channels.index("msedge")

    chrome_exe = tmp_path / "chrome.exe"
    edge_exe = tmp_path / "msedge.exe"
    chrome_exe.write_bytes(b"MZ")
    edge_exe.write_bytes(b"MZ")

    monkeypatch.setattr(runtime.os, "name", "nt")
    monkeypatch.setattr(
        runtime,
        "installed_browser_candidates",
        lambda: [("chrome", chrome_exe), ("msedge", edge_exe)],
    )

    # Both safe >=155 -> Chrome preferred for reliable background PDF viewer save
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: {chrome_exe: 159, edge_exe: 158}.get(p),
    )
    assert runtime.fixed_installed_browser() == ("chrome", chrome_exe)
    kw, meta = runtime.resolve_managed_browser_launch(
        headless=False, portable_browser_fn=lambda: None
    )
    assert kw == {"headless": False, "channel": "chrome"}
    assert meta["source"] == "safe_installed_channel"
    assert meta["channel"] == "chrome"

    # Edge-only Windows host (no Chrome installed) -> seamlessly selects Edge
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: {chrome_exe: None, edge_exe: 158}.get(p),
    )
    assert runtime.fixed_installed_browser() == ("msedge", edge_exe)
    kw_edge, meta_edge = runtime.resolve_managed_browser_launch(
        headless=False, portable_browser_fn=lambda: None
    )
    assert kw_edge == {"headless": False, "channel": "msedge"}
    assert meta_edge["channel"] == "msedge"

    # Chrome in affected 152-154 range -> skipped in favor of safe Edge 158
    monkeypatch.setattr(
        runtime,
        "windows_browser_major",
        lambda p: {chrome_exe: 153, edge_exe: 158}.get(p),
    )
    assert runtime.fixed_installed_browser() == ("msedge", edge_exe)

    # Explicit executable_path and explicit channel are never silently overridden
    kw_exp, meta_exp = runtime.resolve_managed_browser_launch(
        headless=False, executable_path=edge_exe
    )
    assert kw_exp == {"headless": False, "executable_path": str(edge_exe)}
    assert meta_exp["source"] == "explicit_executable_path"


@pytest.mark.parametrize(
    ("edge", "hidden_ready", "expect_success"),
    [
        (True, True, True),
        (False, True, False),
        (True, False, False),
    ],
)
def test_edge_hidden_toolbar_background_save_succeeds_without_focus_theft(
    tmp_path, monkeypatch, edge, hidden_ready, expect_success
):
    from an_testkit.browser_fakes import fixture, target

    path = "edge_pdf/index.html" if edge else "index.html"
    url = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/" + path
    context, page, capture, commands = fixture(
        tmp_path,
        [
            target("other", "other-page", url=url),
            target("owned", "owned-page", url=url),
        ],
    )
    clock = [0.0]
    focus_calls = []
    waits = []
    monkeypatch.setattr(viewer.time, "monotonic", lambda: clock[0])
    page.wait_for_timeout = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000.0)
    page.bring_to_front = lambda: focus_calls.append(clock[0])
    monkeypatch.setattr(
        viewer,
        "_target_command",
        lambda *args: (
            {
                "result": {
                    "value": {
                        "ready": False,
                        "hiddenToolbarReady": hidden_ready,
                    }
                }
            }
            if args[3] == "Runtime.evaluate"
            else {}
        ),
    )
    saved = tmp_path / "owned-edge-bg.pdf"
    saved.write_bytes(_make_pdf_bytes())

    def wait(owner, seconds):
        assert owner is page
        waits.append(seconds)
        return saved, page.url

    diagnostics: list[str] = []
    result = viewer.trigger_pdf_viewer_save(
        context,
        page,
        doi="10.1000/edge-bg",
        output_dir=tmp_path,
        expected_title=None,
        timeout=8.0,
        max_bytes=100_000,
        owned_page_only=True,
        native_capture=capture,
        owned_frame_ids=set(),
        download_wait=wait,
        diagnostics=diagnostics,
        allow_page_activation=False,
    )
    assert focus_calls == []  # Never steals user focus when allow_page_activation=False
    assert [
        p["targetId"] for method, p in commands if method == "Target.attachToTarget"
    ] == ["owned"]
    if expect_success:
        assert result == (saved, tmp_path)
        assert waits and diagnostics == ["NativePdfViewerEdgeHiddenToolbarSave"]
    else:
        assert result is None
        assert not waits
        assert diagnostics == ["NativePdfViewerLocalSaveControlUnavailable"]


# ---------------------------------------------------------------------------
# 2. Fake-IP IPv6 Scope Consistency (WO-06 / M0 / CLI / UI Labels)
# ---------------------------------------------------------------------------


def test_fake_ip_scope_default_off_and_unified_across_code_cli_and_labels(capsys):
    for ip_url in ("https://198.18.0.5/doc.pdf", "https://[2001:2::f3]/doc.pdf"):
        # Strict default OFF
        with pytest.raises(AcquisitionUnsafeUrlError):
            validate_safe_url(ip_url)
        with pytest.raises(ValueError):
            validate_browser_network_url(ip_url)
        with pytest.raises(ValueError):
            installer._validate_https_public_url(ip_url, resolve_dns=False)

        # Explicit opt-in HTTPS allowed
        assert validate_safe_url(ip_url, allow_fake_ip=True) == ip_url
        assert validate_browser_network_url(ip_url, allow_fake_ip=True) == ip_url
        assert (
            installer._validate_https_public_url(
                ip_url, resolve_dns=False, allow_fake_ip=True
            )
            == ip_url
        )

    # HTTP fake-IP always rejected even with allow_fake_ip=True
    for http_fake in ("http://198.18.0.5/doc.pdf", "http://[2001:2::f3]/doc.pdf"):
        with pytest.raises(AcquisitionUnsafeUrlError):
            validate_safe_url(http_fake, allow_fake_ip=True)
        with pytest.raises(ValueError):
            validate_browser_network_url(http_fake, allow_fake_ip=True)

    # Real private/loopback/metadata/CGNAT/ULA/link-local remain blocked even with opt-in
    for blocked in (
        "https://127.0.0.1/x",
        "https://10.0.0.1/x",
        "https://172.16.0.1/x",
        "https://192.168.1.1/x",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/x",
        "https://[::1]/x",
        "https://[fc00::1]/x",
        "https://[fe80::1]/x",
        "https://[::ffff:127.0.0.1]/x",
    ):
        with pytest.raises(AcquisitionUnsafeUrlError):
            validate_safe_url(blocked, allow_fake_ip=True)
        with pytest.raises(ValueError):
            validate_browser_network_url(blocked, allow_fake_ip=True)
        with pytest.raises(ValueError):
            installer._validate_https_public_url(
                blocked, resolve_dns=False, allow_fake_ip=True
            )

    # CLI help consistency (acquire + browser-install)
    for subcmd in ("acquire", "browser-install"):
        with pytest.raises(SystemExit) as exc:
            cli.entrypoint([subcmd, "--help"])
        assert exc.value.code == 0
        help_text = capsys.readouterr().out
        assert "198.18.0.0/15" in help_text
        assert "2001:2::/48" in help_text
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in help_text)

    # UI labels & help consistency
    for key in ("allow_fake_ip", "browser.allow_fake_ip"):
        assert "198.18.0.0/15" in PARAMETER_LABELS[key]
        assert "2001:2::/48" in PARAMETER_LABELS[key]
        assert "198.18.0.0/15" in PARAMETER_HELP[key]
        assert "2001:2::/48" in PARAMETER_HELP[key]
        assert "默认关闭" in PARAMETER_HELP[key]


# ---------------------------------------------------------------------------
# 3. WO-06 (A1-10, A1-13) & WO-08 (A1-27, A1-28, A1-29, Format Gates)
# ---------------------------------------------------------------------------


def test_a1_10_large_inline_pdf_over_5mib_defers_single_shot_base64_and_streams(
    tmp_path,
):
    assert sb_mod._MAX_INLINE_BASE64_BYTES == 5 * 1024 * 1024

    class GuardedFrameSession:
        def __init__(self):
            self.calls = []

        def send(self, method, params=None):
            self.calls.append((method, params))
            pytest.fail("Must not call single-shot Network.getResponseBody for >5 MiB")

    transport = sb_mod.SupplementBrowserTransport(
        SimpleNamespace(config=SimpleNamespace(allow_fake_ip=False)),
        doi="10.1000/large-si",
    )
    frame_session = GuardedFrameSession()
    big_size = 6 * 1024 * 1024
    read_ids: set[str] = set()
    res = transport._network_pdf_resource(
        frame_session,
        network_responses={
            "req-big": {
                "url": "https://www.nature.com/articles/s1/large.pdf",
                "status": 200,
                "mime": "application/pdf",
                "headers": {
                    "content-type": "application/pdf",
                    "content-length": str(big_size),
                },
                "frameId": "owned-frame",
            }
        },
        network_finished={"req-big"},
        network_read_ids=read_ids,
        url="https://www.nature.com/articles/s1/large.pdf",
        source_page="https://www.nature.com/articles/s1",
        output_dir=tmp_path,
        max_bytes=20 * 1024 * 1024,
        owned_frames={"owned-frame"},
        max_base64_bytes=sb_mod._MAX_INLINE_BASE64_BYTES,
    )
    assert res is None
    assert frame_session.calls == []
    assert "req-big" not in read_ids

    # Cross-origin TypeError in stream_browser_file raises BrowserStreamBlockedError
    class CorsPage:
        def evaluate(self, script, arg=None):
            if "new AbortController" in script:
                return {
                    "ok": False,
                    "reason": "CORS_STREAM_BLOCKED",
                    "errorType": "TypeError",
                    "message": "Failed to fetch",
                }
            return None

    with pytest.raises(BrowserStreamBlockedError, match="CORS_STREAM_BLOCKED"):
        stream_browser_file(
            CorsPage(),
            "https://cdn.example/large.pdf",
            output_dir=tmp_path,
            max_bytes=20 * 1024 * 1024,
            timeout=5,
            allowed_url=lambda _u: True,
        )


def test_cross_origin_302_cdn_redirect_correlates_native_download_after_cors_fallback(
    monkeypatch, tmp_path
):
    """After CORS_STREAM_BLOCKED, a validated 302 redirect to an official CDN correlates cleanly."""
    source_page = "https://www.nature.com/articles/s41467-025-00001-x"
    initial_url = "https://www.nature.com/articles/s41467-025-00001-x/si.pdf"
    cdn_url = "https://static-content.springer.com/esm/art/si.pdf"
    pdf_bytes = _make_pdf_bytes()

    class MultiCdpSession:
        def __init__(self):
            self.listeners: dict[str, list] = {}

        def on(self, event, cb):
            self.listeners.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            if event in self.listeners and cb in self.listeners[event]:
                self.listeners[event].remove(cb)

        def emit(self, event, payload):
            for cb in list(self.listeners.get(event, ())):
                cb(payload)

        def send(self, method, _params=None):
            if method == "Target.getBrowserContexts":
                return {"browserContextIds": []}
            return {}

        def detach(self):
            pass

    class FrameSession:
        def on(self, *_a, **_kw):
            pass

        def remove_listener(self, *_a, **_kw):
            pass

        def send(self, method, _params=None):
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "owned-frame"}}}
            return {}

        def detach(self):
            pass

    browser_session_cdp = MultiCdpSession()
    cdp_ctx = SimpleNamespace(
        pages=[],
        browser=SimpleNamespace(new_browser_cdp_session=lambda: browser_session_cdp),
        new_cdp_session=lambda _page: FrameSession(),
    )
    created_captures = []

    class FakePage:
        url = "about:blank"
        main_frame = object()

        def __init__(self):
            self.handlers: dict[str, list] = {}
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def route(self, _pat, _cb):
            pass

        def unroute(self, _pat, _cb):
            pass

        def on(self, event, cb):
            self.handlers.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            if event in self.handlers and cb in self.handlers[event]:
                self.handlers[event].remove(cb)

        def goto(self, target_url, **_kw):
            req = SimpleNamespace(
                url=target_url, redirected_from=None, frame=self.main_frame
            )
            resp_302 = SimpleNamespace(
                url=target_url,
                status=302,
                headers={"location": cdn_url},
                request=req,
            )
            for cb in list(self.handlers.get("response", ())):
                cb(resp_302)
            # Simulate Chromium following 302 directly to CDN download without
            # firing a second Playwright route callback.
            cap = created_captures[-1]
            (cap.staging_dir / "cdn-guid-1").write_bytes(pdf_bytes)
            browser_session_cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "cdn-guid-1", "url": cdn_url, "frameId": "owned-frame"},
            )
            browser_session_cdp.emit(
                "Browser.downloadProgress",
                {
                    "guid": "cdn-guid-1",
                    "state": "completed",
                    "receivedBytes": len(pdf_bytes),
                },
            )
            raise RuntimeError("Download is starting")

        def wait_for_timeout(self, _ms):
            pass

    fake_page = FakePage()
    orig_create = sb_mod.create_download_capture

    def spy_create(*args, **kwargs):
        cap = orig_create(*args, **kwargs)
        created_captures.append(cap)
        return cap

    monkeypatch.setattr(sb_mod, "create_download_capture", spy_create)
    session = SimpleNamespace(
        _context=cdp_ctx,
        config=SimpleNamespace(allow_fake_ip=False, navigation_timeout=5.0),
        new_background_page=lambda: fake_page,
        unregister_controlled_page=lambda _p: None,
        pump_events=lambda: None,
    )
    transport = sb_mod.SupplementBrowserTransport(
        session, doi="10.1038/s41467-025-00001-x"
    )
    res = transport._native_file(
        initial_url,
        source_page=source_page,
        output_dir=tmp_path / "out",
        max_bytes=10 * 1024 * 1024,
        timeout=5.0,
    )
    assert res.final_url == cdn_url
    assert res.local_path.read_bytes() == pdf_bytes
    assert not any(
        d.get("status") == "BROWSER_NATIVE_DOWNLOAD_NOT_CORRELATED"
        for d in transport.diagnostics
    )


def test_a1_13_cli_start_cdp_browser_enforces_profile_lease_and_bypasses_proxy(
    monkeypatch, tmp_path
):
    profile = tmp_path / "cdp-profile"
    spawned = []
    monkeypatch.setattr(cli, "_find_browser", lambda: Path("C:/Chrome/chrome.exe"))
    monkeypatch.setattr(
        cli.subprocess, "Popen", lambda args, **kw: spawned.append(args)
    )
    monkeypatch.setattr(cli, "_cdp_ready", lambda endpoint: True)

    # When another AN task holds ProfileLease, _start_cdp_browser must fail closed
    lease = ProfileLease(profile)
    try:
        with pytest.raises(NormalBrowserError, match="already in use"):
            cli._start_cdp_browser("http://127.0.0.1:9333", profile)
        assert spawned == []
    finally:
        lease.close()

    # Once released, _start_cdp_browser succeeds and releases its own launch lease
    cli._start_cdp_browser("http://127.0.0.1:9333", profile, use_system_proxy=False)
    assert len(spawned) == 1
    assert "--no-proxy-server" in spawned[0]
    follow_up = ProfileLease(profile)
    follow_up.close()


def test_a1_27_acs_standalone_falls_back_to_doi_metadata_when_figshare_absent(
    monkeypatch, tmp_path
):
    doi = "10.1021/acs.jacs.5c00001"
    expected_title = "Electrocatalytic CO2 Reduction on Cu2O Surfaces"
    landing_url = f"https://pubs.acs.org/doi/{doi}"
    si_url = f"https://pubs.acs.org/doi/suppl/{doi}/suppl_file/ja5c00001_si_001.pdf"
    pdf_body = _make_pdf_bytes()
    meta_calls: list[str] = []
    fetched_pages: list[str] = []

    monkeypatch.setattr(
        figshare_mod,
        "discover_acs_attachments",
        lambda **kw: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [{"status": "NOT_FOUND", "source": "official_ACS_Figshare"}],
        },
    )

    def fake_get_metadata(req_doi: str) -> PaperMetadata:
        meta_calls.append(req_doi)
        return PaperMetadata(
            doi=req_doi,
            title=expected_title,
            authors=(),
            journal="J. Am. Chem. Soc.",
            issn=(),
            published_date="2025-01-01",
            year=2025,
            publisher="American Chemical Society",
            work_type="journal-article",
            volume=None,
            issue=None,
            pages=None,
            url=landing_url,
        )

    def fake_page_fetch(url: str, **_kw):
        fetched_pages.append(url)
        if url == landing_url:
            return SimpleNamespace(
                requested_url=url,
                final_url=landing_url,
                text=(
                    f'<html><head><meta name="citation_doi" content="{doi}">'
                    f'<meta name="citation_title" content="{expected_title}"></head>'
                    f'<body><a href="{si_url}">Supporting Information (PDF)</a></body></html>'
                ),
                body_truncated=False,
                redirects=(),
            )
        raise OSError("doi.org unavailable in offline test")

    def fake_file_fetch(url: str, *, output_dir: Path, **_kw):
        out = Path(output_dir) / "ja5c00001_si_001.pdf"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pdf_body)
        return SimpleNamespace(
            requested_url=url,
            final_url=url,
            http_status=200,
            content_type="application/pdf",
            size_bytes=len(pdf_body),
            sha256=hashlib.sha256(pdf_body).hexdigest(),
            local_path=out,
        )

    monkeypatch.setattr(standalone_mod, "get_metadata", fake_get_metadata)
    library = LibraryService(tmp_path / "lib")
    service = StandaloneSupplementService(library)
    result = service.acquire(
        doi,
        pmc_lookup=lambda *_: None,
        page_fetch=fake_page_fetch,
        file_fetch=fake_file_fetch,
    )
    assert result["status"] == "COMPLETED"
    assert meta_calls == [doi]
    assert landing_url in fetched_pages
    assert len(result["items"]) == 1
    assert result["items"][0]["status"] == "SAVED"
    receipt_path = Path(result["items"][0]["source_record"])
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["title"] == expected_title


def test_a1_28_supplement_markup_preserves_nested_containers_across_stray_endtags():
    html = """
    <article>
      <div class="supplementary-material">
        <a href="/si-a.pdf">Item A</a>
      </article>
      <a href="/si-b.csv">Item B</a>
    </div>
    <a href="/unrelated-after.pdf">Plain Link</a>
    <section>
      <nav>
        </section>
        <a href="/nav-leak.pdf">Supplementary Material</a>
      </nav>
    <ul>
      <li class="row">
        <div class="source-data">
          <a href="/sd-1.xlsx">Table 1</a>
        </li>
        <a href="/sd-2.csv">Table 2</a>
      </div>
    </ul>
    """
    parser = SupplementMarkup(supplements_mod.attachment_role)
    parser.feed(html)
    extracted = [(link.url, role) for link, role in parser.candidates()]
    assert ("/si-a.pdf", "SUPPLEMENT") in extracted
    assert ("/si-b.csv", "SUPPLEMENT") in extracted
    assert ("/unrelated-after.pdf", None) in extracted
    assert not any(url == "/nav-leak.pdf" for url, _ in extracted)
    assert ("/sd-1.xlsx", "SOURCE_DATA") in extracted
    assert ("/sd-2.csv", "SOURCE_DATA") in extracted


def test_a1_29_validate_parent_normalizes_greek_latex_diacritics_strict_on_conflicts(
    tmp_path,
):
    doi = "10.1000/chem-title"
    lib_root = tmp_path / "lib"
    lib_root.mkdir()
    main_pdf = lib_root / "main.pdf"
    main_pdf.write_bytes(_make_pdf_bytes())
    register_local_pdf(
        main_pdf,
        output_dir=lib_root,
        doi=doi,
        title="α-Fe₂O₃ on Brønsted sites for CO₂ electroreduction (Ångström scale)",
    )
    main = validate_parser_input(main_pdf)

    # Equivalent chemical/Greek/LaTeX/diacritic variants on the exact same DOI pass
    StandaloneSupplementService.validate_parent(
        {
            "doi": doi,
            "title": (
                r"alpha-Fe<sub>2</sub>O<sub>3</sub> on Bronsted sites for "
                r"\mathrm{CO}_2 electroreduction (Angstrom scale)"
            ),
            "sha256": "a" * 64,
        },
        main,
    )

    # Different DOI strictly rejected
    with pytest.raises(ValueError, match="does not match"):
        StandaloneSupplementService.validate_parent(
            {"doi": "10.1000/other", "title": main.title, "sha256": "a" * 64},
            main,
        )

    # Different title on same DOI strictly rejected (including distinct Part I vs II)
    for bad_title in (
        "Completely Unrelated Paper",
        "α-Fe₂O₃ on Brønsted sites for CO₂ electroreduction (Ångström scale) Part II",
    ):
        with pytest.raises(ValueError, match="does not match"):
            StandaloneSupplementService.validate_parent(
                {"doi": doi, "title": bad_title, "sha256": "a" * 64},
                main,
            )


def test_wo08_format_gates_forged_mp4_truncated_rar_and_encrypted_pdf(tmp_path):
    forged_mp4 = tmp_path / "forged.mp4"
    forged_mp4.write_bytes(b"NOT_AN_MP4_CONTAINER_PAYLOAD" * 4)
    with pytest.raises(ValueError):
        supplements_mod._validate_attachment(forged_mp4, ".mp4")

    forged_mov = tmp_path / "forged.mov"
    forged_mov.write_bytes(b"\x00" * 128)
    with pytest.raises(ValueError):
        supplements_mod._validate_attachment(forged_mov, ".mov")

    valid_mp4 = tmp_path / "valid.mp4"
    valid_mp4.write_bytes(
        _bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        + _bmff_box(b"moov", b"\x00" * 16)
        + _bmff_box(b"mdat", b"\x00" * 16)
    )
    assert supplements_mod._validate_attachment(valid_mp4, ".mp4")["parseable"] is False

    trunc_rar = tmp_path / "trunc.rar"
    trunc_rar.write_bytes(b"Rar!\x1a\x07\x01\x00")
    with pytest.raises(ValueError):
        supplements_mod._validate_attachment(trunc_rar, ".rar")

    valid_rar = tmp_path / "valid.rar"
    valid_rar.write_bytes(_valid_rar5_bytes())
    rar_meta = supplements_mod._validate_attachment(valid_rar, ".rar")
    assert rar_meta["integrity_depth"] == "header_verified_only"
    assert rar_meta["parseable"] is False

    enc_pdf = tmp_path / "locked.pdf"
    enc_pdf.write_bytes(_make_pdf_bytes(encrypt_password="secret"))
    enc_meta = supplements_mod._validate_attachment(enc_pdf, ".pdf")
    assert enc_meta["parseable"] is False
    assert enc_meta["unparseable_reason"] == "encrypted_or_empty_pdf"

    empty_pages_pdf = tmp_path / "zero_pages.pdf"
    empty_pages_pdf.write_bytes(_make_pdf_bytes(pages=0))
    empty_meta = supplements_mod._validate_attachment(empty_pages_pdf, ".pdf")
    assert empty_meta["parseable"] is False
    assert empty_meta["unparseable_reason"] == "encrypted_or_empty_pdf"


# ---------------------------------------------------------------------------
# 4. Adversarial Review Follow-ups (T2-P1-01 & T2-P2-01..04)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        '<div class="supplementary-material"><nav></div><a href="https://www.nature.com/articles/other/nav-leak.pdf">Supplementary Material</a></nav>',
        '<section class="supplementary-material"><nav></section><a href="https://www.nature.com/articles/other/nav-leak.pdf">Supplementary Material</a></nav>',
        '<div class="supplementary-material"><footer></div><a href="https://www.nature.com/articles/other/footer-leak.pdf">Supplementary Material</a></footer>',
        '<div class="supplementary-material"><template></div><a href="https://www.nature.com/articles/other/template-leak.pdf">Supplementary Material</a></template>',
        '<div class="supplementary-material"><section><nav></div><a href="https://www.nature.com/articles/other/nested-nav-leak.pdf">Supplementary Material</a></nav></section>',
        '<article class="supplementary-material"><nav></article><a href="https://www.nature.com/articles/other/art-nav-leak.pdf">Supplementary Material</a></nav>',
        '<main><nav></main><a href="https://www.nature.com/articles/other/main-nav-leak.pdf">Supplementary Material</a></nav>',
        '<ul><nav></ul><a href="https://www.nature.com/articles/other/ul-nav-leak.pdf">Supplementary Material</a></nav>',
    ],
)
def test_t2_p1_01_stray_endtags_never_pop_hidden_containers_or_leak_to_discover_attachments(
    snippet,
):
    doi = "10.1038/s41467-025-00001-x"
    page_url = f"https://www.nature.com/articles/{doi.split('/', 1)[1]}"
    html = (
        f'<html><head><meta name="citation_doi" content="{doi}"></head>'
        f"<body>{snippet}</body></html>"
    )
    parser = SupplementMarkup(supplements_mod.attachment_role)
    parser.feed(html)
    assert parser.candidates() == []
    discovered = supplements_mod.discover_attachments(html, page_url, doi=doi)
    assert discovered["items"] == []


def test_t2_p2_01_wait_ready_does_not_latch_stale_hidden_toolbar_ready(
    tmp_path, monkeypatch
):
    from an_testkit.browser_fakes import fixture, target

    url = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/edge_pdf/index.html"
    context, page, capture, _commands = fixture(
        tmp_path,
        [target("owned", "owned-page", url=url)],
    )
    clock = [0.0]
    focus_calls = []
    polls_after_focus = [0]
    monkeypatch.setattr(viewer.time, "monotonic", lambda: clock[0])
    page.wait_for_timeout = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000.0)
    page.bring_to_front = lambda: focus_calls.append(clock[0])

    def eval_cmd(*args):
        if args[3] != "Runtime.evaluate":
            return {}
        if focus_calls:
            polls_after_focus[0] += 1
            # Poll 1 transiently reports hiddenToolbarReady=True, then disables/detaches
            return {
                "result": {
                    "value": {
                        "ready": False,
                        "hiddenToolbarReady": polls_after_focus[0] == 1,
                    }
                }
            }
        return {"result": {"value": {"ready": False, "hiddenToolbarReady": False}}}

    monkeypatch.setattr(viewer, "_target_command", eval_cmd)
    diagnostics: list[str] = []
    result = viewer.trigger_pdf_viewer_save(
        context,
        page,
        doi="10.1000/stale-hidden",
        output_dir=tmp_path,
        expected_title=None,
        timeout=8.0,
        max_bytes=100_000,
        owned_page_only=True,
        native_capture=capture,
        owned_frame_ids=set(),
        download_wait=lambda *_: pytest.fail(
            "Must not click disabled/detached control"
        ),
        diagnostics=diagnostics,
        allow_page_activation=True,
    )
    assert result is None
    assert len(focus_calls) == 1
    assert "NativePdfViewerEdgeHiddenToolbarSave" not in diagnostics
    assert diagnostics[-1] == "NativePdfViewerLocalSaveControlUnavailable"


def test_t2_p2_02_chunked_pdf_and_large_inline_response_defer_whole_body_reads(
    tmp_path, monkeypatch
):
    class GuardedFrameSession:
        def __init__(self):
            self.calls = []

        def send(self, method, params=None):
            self.calls.append((method, params))
            pytest.fail(
                "Must not call whole-body Network.getResponseBody for chunked/large PDF"
            )

    transport = sb_mod.SupplementBrowserTransport(
        SimpleNamespace(config=SimpleNamespace(allow_fake_ip=False)),
        doi="10.1000/chunked-si",
    )
    frame_session = GuardedFrameSession()
    read_ids: set[str] = set()

    # 1. Chunked inline PDF (no Content-Length) with defer_unknown_size=True defers pre-viewer
    res = transport._network_pdf_resource(
        frame_session,
        network_responses={
            "req-chunked": {
                "url": "https://www.nature.com/articles/s1/chunked.pdf",
                "status": 200,
                "mime": "application/pdf",
                "headers": {"content-type": "application/pdf"},
                "frameId": "owned-frame",
            }
        },
        network_finished={"req-chunked"},
        network_read_ids=read_ids,
        url="https://www.nature.com/articles/s1/chunked.pdf",
        source_page="https://www.nature.com/articles/s1",
        output_dir=tmp_path,
        max_bytes=20 * 1024 * 1024,
        owned_frames={"owned-frame"},
        max_base64_bytes=sb_mod._MAX_INLINE_BASE64_BYTES,
        defer_unknown_size=True,
    )
    assert res is None
    assert frame_session.calls == []
    assert "req-chunked" not in read_ids

    # 2. Chunked inline PDF whose Network.loadingFinished encoded_length > 5 MiB is blocked even post-viewer
    res_big_encoded = transport._network_pdf_resource(
        frame_session,
        network_responses={
            "req-encoded-big": {
                "url": "https://www.nature.com/articles/s1/encoded-big.pdf",
                "status": 200,
                "mime": "application/pdf",
                "headers": {"content-type": "application/pdf"},
                "frameId": "owned-frame",
                "encoded_length": 7 * 1024 * 1024,
            }
        },
        network_finished={"req-encoded-big"},
        network_read_ids=read_ids,
        url="https://www.nature.com/articles/s1/encoded-big.pdf",
        source_page="https://www.nature.com/articles/s1",
        output_dir=tmp_path,
        max_bytes=20 * 1024 * 1024,
        owned_frames={"owned-frame"},
        max_base64_bytes=sb_mod._MAX_INLINE_BASE64_BYTES,
        defer_unknown_size=False,
    )
    assert res_big_encoded is None
    assert frame_session.calls == []

    # 3. _inline_attachment_response & _inline_pdf_response defer >5 MiB without calling response.body()
    class LargeInlineResponse:
        def __init__(self, url: str, content_type: str, size: int):
            self.url = url
            self.status = 200
            self.headers = {
                "content-type": content_type,
                "content-length": str(size),
            }

        def body(self):
            pytest.fail("Must not call single-shot response.body() above 5 MiB")

    big_png = LargeInlineResponse(
        "https://www.nature.com/articles/s1/fig.png", "image/png", 8 * 1024 * 1024
    )
    assert (
        transport._inline_attachment_response(
            big_png,
            url=big_png.url,
            source_page="https://www.nature.com/articles/s1",
            output_dir=tmp_path,
            max_bytes=20 * 1024 * 1024,
            deadline=9999999999.0,
        )
        is None
    )
    big_pdf = LargeInlineResponse(
        "https://www.nature.com/articles/s1/big.pdf", "application/pdf", 8 * 1024 * 1024
    )
    assert (
        transport._inline_pdf_response(
            big_pdf,
            url=big_pdf.url,
            source_page="https://www.nature.com/articles/s1",
            output_dir=tmp_path,
            max_bytes=20 * 1024 * 1024,
            deadline=9999999999.0,
        )
        is None
    )
    assert any(
        d.get("reason") == "DEFERRED_OVER_INLINE_BASE64_LIMIT"
        for d in transport.diagnostics
    )

    # 4. Deferred >5 MiB inline non-PDF falls back cleanly to bounded chunked stream_browser_file
    streamed_file = tmp_path / "streamed-fig.png"
    streamed_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    stream_calls = []

    def fake_stream(page, target_url, **kwargs):
        stream_calls.append((target_url, kwargs["max_bytes"]))
        return SimpleNamespace(
            requested_url=target_url,
            final_url=target_url,
            http_status=200,
            content_type="image/png",
            local_path=streamed_file,
            size_bytes=streamed_file.stat().st_size,
            sha256="c" * 64,
        )

    monkeypatch.setattr(sb_mod, "stream_browser_file", fake_stream)
    streamed = transport._inline_attachment_stream(
        SimpleNamespace(url=big_png.url),
        response=big_png,
        url=big_png.url,
        source_page="https://www.nature.com/articles/s1",
        output_dir=tmp_path,
        max_bytes=20 * 1024 * 1024,
        deadline=9999999999.0,
    )
    assert streamed is not None
    assert streamed.local_path == streamed_file
    assert stream_calls == [(big_png.url, 20 * 1024 * 1024)]
    assert any(
        d.get("status") == "BROWSER_NATIVE_FILE_STREAM"
        and d.get("reason") == "ATTACHMENT_BYTES_RECEIVED"
        for d in transport.diagnostics
    )


def test_t2_p2_03_installer_fake_ip_matches_safety_and_security_on_bool_and_ipv4_mapped():
    # Reject non-bool allow_fake_ip consistently with safety.py & security.py
    for bad_flag in (1, 0, "true", None):
        with pytest.raises(TypeError, match="bool"):
            installer._validate_https_public_url(
                "https://198.18.0.5/cft",
                resolve_dns=False,
                allow_fake_ip=bad_flag,  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="bool"):
            validate_safe_url("https://198.18.0.5/cft", allow_fake_ip=bad_flag)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="bool"):
            validate_browser_network_url(
                "https://198.18.0.5/cft",
                allow_fake_ip=bad_flag,  # type: ignore[arg-type]
            )

    # Reject IPv4-mapped IPv6 fake-IP consistently across all three validators
    mapped_fake = "https://[::ffff:198.18.0.5]/cft"
    with pytest.raises(ValueError, match="non-public"):
        installer._validate_https_public_url(
            mapped_fake, resolve_dns=False, allow_fake_ip=True
        )
    with pytest.raises(AcquisitionUnsafeUrlError):
        validate_safe_url(mapped_fake, allow_fake_ip=True)
    with pytest.raises(ValueError, match="non-public"):
        validate_browser_network_url(mapped_fake, allow_fake_ip=True)


@pytest.mark.parametrize(
    ("main_title", "latex_variant"),
    [
        ("CO₂ reduction", r"\mathrm{CO_{2}} reduction"),
        ("α-Fe₂O₃ catalyst", r"$\alpha$-\mathrm{Fe_{2}O_{3}} catalyst"),
        ("Cu²⁺ reduction", r"\mathrm{Cu^{2+}} reduction"),
        ("CO₂ reduction", r"{\rm CO}_2 reduction"),
        ("CO₂ reduction on Fe₂O₃", r"\ce{CO2} reduction on \ce{Fe2O3}"),
        ("Fe₂O₃ nanoparticles", r"Fe\textsubscript{2}O\textsubscript{3} nanoparticles"),
        ("Cu²⁺ electrocatalyst", r"Cu\textsuperscript{2+} electrocatalyst"),
        ("ε-Fe₂O₃ magnetism", r"$\varepsilon$-Fe$_2$O$_3$ magnetism"),
        ("φ-phase and θ-angle", r"$\varphi$-phase and $\vartheta$-angle"),
        (
            "ρ-value and σ-bond and π-stack",
            r"$\varrho$-value and $\varsigma$-bond and $\varpi$-stack",
        ),
    ],
)
def test_t2_p2_04_normalized_parent_title_handles_nested_latex_and_variant_greek(
    tmp_path, main_title, latex_variant
):
    doi = "10.1000/latex-title"
    lib_root = tmp_path / "lib"
    lib_root.mkdir()
    main_pdf = lib_root / "main.pdf"
    main_pdf.write_bytes(_make_pdf_bytes())
    register_local_pdf(main_pdf, output_dir=lib_root, doi=doi, title=main_title)
    main = validate_parser_input(main_pdf)
    StandaloneSupplementService.validate_parent(
        {"doi": doi, "title": latex_variant, "sha256": "b" * 64},
        main,
    )
    # Distinct chemical/phase titles must remain strictly rejected
    with pytest.raises(ValueError, match="does not match"):
        StandaloneSupplementService.validate_parent(
            {"doi": doi, "title": latex_variant + " Part II", "sha256": "b" * 64},
            main,
        )
