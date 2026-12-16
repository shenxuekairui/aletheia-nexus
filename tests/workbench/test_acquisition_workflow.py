"""Unit tests for extracted acquisition workflow preferences, postprocessor, and import workers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from an_testkit.media import bmff_box, mp4_bytes
from pypdf import PdfWriter

from aletheia_nexus.workbench.acquisition_workflow import (
    AcquisitionPostprocessor,
    acquisition_postprocess_snapshot,
    acquisition_recipe,
    acquisition_workflow_preferences,
    import_attachment_worker,
    import_papers_worker,
    read_acquisition_preset,
)
from aletheia_nexus.workbench.library import LibraryService


def _write_blank_pdf(path: Path) -> Path:
    writer = PdfWriter()
    writer.add_blank_page(width=180, height=240)
    with path.open("wb") as stream:
        writer.write(stream)
    return path


def test_workflow_preferences_and_recipe_strip_consent():
    cleaned = acquisition_workflow_preferences(
        {
            "template": "{year}-{title_zh}",
            "folder": "催化/光催化",
            "tags": ["TiO2", " TiO2 ", "光催化"],
            "collection": " 核心文献 ",
            "auto_parse": True,
            "title_translation": {
                "enabled": True,
                "consent": True,
                "options": {"max_cost": 1.5},
            },
        }
    )
    assert "consent" not in cleaned["title_translation"]
    assert cleaned["tags"] == ["TiO2", "光催化"]
    assert cleaned["collection"] == "核心文献"

    legacy = read_acquisition_preset({"public_only": True})
    assert legacy["parameters"]["public_only"] is True
    assert legacy["workflow"]["auto_parse"] is False

    recipe = acquisition_recipe(
        {"public_only": False, "browser_enabled": True}, cleaned
    )
    assert recipe["parameters"]["public_only"] is False
    assert "consent" not in recipe["workflow"]["title_translation"]


def test_postprocess_snapshot_freezes_parse_options():
    snap = acquisition_postprocess_snapshot(
        {"auto_parse": True}, {"ocr": False, "max_pages": 100}, {"max_pages": 50}
    )
    assert snap["parse_options"] == {"ocr": False, "max_pages": 50}
    off = acquisition_postprocess_snapshot({"auto_parse": False}, {"ocr": False})
    assert "parse_options" not in off
    with pytest.raises(ValueError):
        acquisition_postprocess_snapshot({"auto_parse": True}, "not-dict")


def test_import_papers_and_attachment_workers_honor_skip_and_postprocess(tmp_path):
    pdf1 = _write_blank_pdf(tmp_path / "p1.pdf")
    pdf2 = _write_blank_pdf(tmp_path / "p2.pdf")
    si = tmp_path / "si.csv"
    si.write_text("a,b\n1,2\n", encoding="utf-8")

    library = LibraryService(tmp_path / "library")
    translated_calls = []

    class FakeTranslation:
        def translate(self, ids, options, *, consent, context):
            translated_calls.append((ids, consent, context.should_skip("any")))
            return {"status": "COMPLETED", "items": ids, "calls": []}

    ctx = SimpleNamespace(library=library, translation=FakeTranslation())
    skips = [False, True, True]

    class Ctx:
        def __init__(self):
            self.records = []

        def checkpoint(self):
            pass

        def progress(self, *args, **kwargs):
            pass

        def should_skip(self, *_args):
            return skips.pop(0) if skips else False

        def record(self, *args, **kwargs):
            self.records.append((args, kwargs))

    job_ctx = Ctx()
    report = import_papers_worker(
        ctx,
        [pdf1, pdf2],
        folder="测试",
        tags=("t1",),
        translation={"enabled": True, "consent": True, "options": {}},
    )(job_ctx)
    assert report["status"] == "PARTIAL"
    assert [item["status"] for item in report["items"]] == ["REGISTERED", "SKIPPED"]
    assert translated_calls == [([report["items"][0]["paper"]["id"]], True, False)]

    paper_id = report["items"][0]["paper"]["id"]
    att_report = import_attachment_worker(ctx, paper_id, si, role="SUPPLEMENT")(Ctx())
    assert att_report["status"] == "COMPLETED"
    assert att_report["items"][0]["status"] == "REGISTERED"


def test_postprocessor_translate_missing_english_handles_cjk_and_no_consent(tmp_path):
    pdf = _write_blank_pdf(tmp_path / "zh.pdf")
    library = LibraryService(tmp_path / "library")
    paper = library.import_pdf(pdf, title="光催化二氧化碳还原")
    processor = AcquisitionPostprocessor(SimpleNamespace(library=library))
    res = processor.translate_missing_english(
        [paper["id"]], {"enabled": True, "consent": False}, SimpleNamespace()
    )
    assert res["status"] == "COMPLETED" and res["pending"] == 0


def test_reacquire_supplements_for_papers_runs_real_task_manager_and_preserves_main(
    tmp_path, monkeypatch
):
    import hashlib
    import io
    import json
    import struct
    import zlib

    from an_testkit.library import make_verified_paper
    from an_testkit.pdf import pdf_bytes
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.components.stage_progress import (
        compute_task_stages,
    )

    def _rar5_vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def _rar5_block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = _rar5_vint(head_type) + _rar5_vint(flags) + payload
        crc_region = _rar5_vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    rar5 = b"Rar!\x1a\x07\x01\x00" + _rar5_block(1, 0, b"\x00") + _rar5_block(5, 0)
    enc_buf = io.BytesIO()
    enc_w = PdfWriter()
    enc_w.add_blank_page(width=100, height=100)
    enc_w.encrypt("pw")
    enc_w.write(enc_buf)
    valid_si_pdf = pdf_bytes(title="Valid SI")

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        p1 = make_verified_paper(
            ctx.library,
            doi="10.1000/reacq-one",
            title="Catalyst Paper One",
            folder="催化",
        )
        # Second verified paper missing DOI (local imported PDF without DOI)
        no_doi_src = tmp_path / "no-doi.pdf"
        _write_blank_pdf(no_doi_src)
        p2 = ctx.library.import_pdf(no_doi_src, title="No DOI Paper", folder="催化")

        p1_pdf = Path(p1["pdf_path"])
        p1_sidecar = Path(p1["sidecar_path"])
        before_p1 = (sha256_file(p1_pdf), p1_sidecar.read_bytes())

        observed_profiles = []
        orig_acquire = sup_mod.acquire_supplements

        def fake_page_fetch(url, **kwargs):
            return SimpleNamespace(
                text=(
                    '<meta name="citation_doi" content="10.1000/reacq-one">'
                    '<a href="/si.pdf">Supplementary Information</a>'
                    '<a href="/archive.rar">Supplementary File</a>'
                    '<a href="/archive-dup.rar">Supplementary File Mirror</a>'
                    '<a href="/enc.pdf">Supplementary Information Encrypted PDF</a>'
                    '<a href="/review.pdf">Peer Review File</a>'
                ),
                final_url="https://www.nature.com/articles/reacq-one",
                body_truncated=False,
                redirects=(),
            )

        bodies = {
            "/si.pdf": valid_si_pdf,
            "/archive.rar": rar5,
            "/archive-dup.rar": rar5,
            "/enc.pdf": enc_buf.getvalue(),
        }

        def fake_file_fetch(url, output_dir, **kwargs):
            key = "/" + url.rsplit("/", 1)[1]
            part = Path(output_dir) / "dl.part"
            part.write_bytes(bodies[key])
            return SimpleNamespace(
                local_path=part,
                sha256=hashlib.sha256(bodies[key]).hexdigest(),
                final_url=url,
            )

        def wrapped_acquire(main_pdf, **kw):
            bs = kw.get("browser_session")
            if bs is not None:
                observed_profiles.append(bs.config.profile_name)
            kw.pop("browser_session", None)
            return orig_acquire(
                main_pdf,
                **kw,
                page_urls=["https://www.nature.com/articles/reacq-one"],
                page_fetch=fake_page_fetch,
                file_fetch=fake_file_fetch,
            )

        monkeypatch.setattr(sup_mod, "acquire_supplements", wrapped_acquire)

        job = ctx.jobs.submit(
            "si_acquisition",
            "为已入库论文补抓 SI",
            [p1["id"], p2["id"]],
            lambda job_ctx: reacquire_supplements_for_papers(
                ctx,
                [p1["id"], p2["id"], p1["id"]],
                browser_profile="si-profile",
                context=job_ctx,
            ),
            parameters={"paper_ids": [p1["id"], p2["id"]]},
        )
        done = wait_job(ctx.jobs, job["id"], timeout=10.0)
        assert done["status"] == "PARTIAL"
        result = done["result"]
        assert result["status"] == "PARTIAL"
        assert result["total"] == 2
        assert result["main_status_unchanged"] is True
        assert observed_profiles == ["si-profile"]

        r1, r2 = result["items"]
        assert r1["paper_id"] == p1["id"] and r1["status"] == "COMPLETED"
        assert (
            r2["paper_id"] == p2["id"]
            and r2["status"] == "SKIPPED"
            and r2["reason"] == "missing_doi"
        )

        si_dir = p1_pdf.parent / "SI"
        assert si_dir.is_dir()
        assert {Path(item["path"]).parent for item in r1["items"]} == {si_dir}
        assert any(
            item.get("integrity_depth") == "header_verified_only"
            for item in r1["items"]
        )
        assert any(
            item.get("unparseable_reason") == "encrypted_or_empty_pdf"
            for item in r1["items"]
        )
        inv_path = Path(r1["inventory_path"])
        assert inv_path == si_dir / "json" / f"{p1_pdf.stem}.si-inventory.json"
        inv_payload = json.loads(inv_path.read_text("utf-8"))
        assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"

        # Main PDF & sidecar hashes remain untouched; library attachments updated cleanly.
        assert (sha256_file(p1_pdf), p1_sidecar.read_bytes()) == before_p1
        validate_parser_input(p1_pdf)
        stages = {s["name"]: s for s in compute_task_stages(done)}
        assert stages["正文"]["pct"] == 0 and stages["正文"]["state"] == "不重下正文"
        assert stages["解析"]["state"] == "未请求"
        assert stages["SI"]["tone"] == "warn"
        assert stages["翻译命名"]["pct"] == 0 and stages["解析"]["pct"] == 0


def test_chain_b_si_reacquisition_browser_transport_formats_inventory_and_recovery(
    tmp_path, monkeypatch
):
    """Chain B (WO-06 + WO-08): real LibraryService + TaskManager + SupplementBrowserTransport
    with malformed HTML, MP4 CORS->CDP fallback, negative stubs, RAR5 CRC + dedup,
    PEER_REVIEW exclusion & MATCHED / MATCHED_ALL_EXCLUDED inventory, and SI_NOT_FOUND recovery.
    """
    import hashlib
    import io
    import json
    import struct
    import threading
    import zlib

    from an_testkit.library import make_verified_paper
    from an_testkit.pdf import pdf_bytes
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.access import browser as browser_mod
    from aletheia_nexus.acquire.access.browser_engine import cdp_relay
    from aletheia_nexus.acquire.access.browser_engine import downloads as downloads_mod
    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services import supplement_figshare, supplement_inventory
    from aletheia_nexus.services import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition import normalize_request
    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )
    from aletheia_nexus.workbench.web.components.stage_progress import (
        compute_task_stages,
    )

    valid_mp4 = mp4_bytes()
    forged_ftyp_only_mp4 = bmff_box(b"ftyp", b"isom\x00\x00\x02\x00isom")

    def _rar5_vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def _rar5_block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = _rar5_vint(head_type) + _rar5_vint(flags) + payload
        crc_region = _rar5_vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    valid_rar5 = (
        b"Rar!\x1a\x07\x01\x00" + _rar5_block(1, 0, b"\x00") + _rar5_block(5, 0)
    )
    truncated_rar_stub = b"Rar!\x1a\x07\x01\x00"

    enc_buf = io.BytesIO()
    enc_w = PdfWriter()
    enc_w.add_blank_page(width=100, height=100)
    enc_w.encrypt("secret")
    enc_w.write(enc_buf)
    encrypted_pdf = enc_buf.getvalue()
    review_pdf = pdf_bytes(title="Peer Review Report")

    doi_p1 = "10.1098/chain-b-one"
    title_p1 = "Chain B Paper One"
    landing_url = "https://royalsocietypublishing.org/doi/10.1098/chain-b-one"

    malformed_html = (
        f'<html><head><meta name="citation_doi" content="{doi_p1}">'
        f"<title>{title_p1}</title></head><body>"
        '<section id="supplementary-information">'
        "<h2>Supplementary Information</h2>"
        '<p><b><a href="https://rsci.silverchair-cdn.com/esm/chain-b/video.mp4">'
        "Supplementary Video 1</a></p></b>"
        '<div><span><a href="https://royalsocietypublishing.org/esm/chain-b/archive-alias.rar">'
        "Supplementary File Mirror</a></div></span>"
        '<p><i><a href="https://royalsocietypublishing.org/esm/chain-b/forged.mp4">'
        "Supplementary Video Forged</a></p></i>"
        '<p><a href="https://royalsocietypublishing.org/esm/chain-b/stub.rar">'
        "Supplementary Archive Stub</a></p>"
        '<p><a href="https://royalsocietypublishing.org/esm/chain-b/encrypted.pdf">'
        "Supplementary Information Encrypted PDF</a></p>"
        '<p><a href="https://royalsocietypublishing.org/esm/chain-b/review-html.pdf">'
        "Peer Review File</a></p>"
        "</section></body></html>"
    )

    payload_by_url = {
        "https://ndownloader.figshare.com/files/8001": (
            valid_rar5,
            "https://ndownloader.figshare.com/files/8001",
        ),
        "https://rsci.silverchair-cdn.com/esm/chain-b/video.mp4": (
            valid_mp4,
            "https://silverchair-cdn.com/full/esm/video.mp4",
        ),
        "https://royalsocietypublishing.org/esm/chain-b/archive-alias.rar": (
            valid_rar5,
            "https://royalsocietypublishing.org/esm/chain-b/archive-alias.rar",
        ),
        "https://royalsocietypublishing.org/esm/chain-b/forged.mp4": (
            forged_ftyp_only_mp4,
            "https://royalsocietypublishing.org/esm/chain-b/forged.mp4",
        ),
        "https://royalsocietypublishing.org/esm/chain-b/stub.rar": (
            truncated_rar_stub,
            "https://royalsocietypublishing.org/esm/chain-b/stub.rar",
        ),
        "https://royalsocietypublishing.org/esm/chain-b/encrypted.pdf": (
            encrypted_pdf,
            "https://royalsocietypublishing.org/esm/chain-b/encrypted.pdf",
        ),
    }

    # Figshare official manifest for P1: 1 SUPPLEMENT (RAR5) + 1 PEER_REVIEW (excluded).
    rar_md5 = hashlib.md5(valid_rar5).hexdigest()
    review_md5 = hashlib.md5(review_pdf).hexdigest()
    mid_run_started = threading.Event()
    mid_run_continue = threading.Event()

    def _fake_figshare_read_json(url, *, timeout=30.0, search=None):
        del timeout, search
        if url.endswith("/search"):
            mid_run_started.set()
            assert mid_run_continue.wait(timeout=5.0)
            payload = [
                {
                    "id": 80001,
                    "doi": "10.6084/m9.figshare.80001",
                    "resource_doi": doi_p1,
                    "resource_title": title_p1,
                    "url_public_html": "https://rs.figshare.com/articles/dataset/80001",
                }
            ]
        else:
            payload = {
                "id": 80001,
                "version": 1,
                "doi": "10.6084/m9.figshare.80001",
                "resource_doi": doi_p1,
                "resource_title": title_p1,
                "title": "Supplementary Files",
                "url_public_html": "https://rs.figshare.com/articles/dataset/80001",
                "is_public": True,
                "is_confidential": False,
                "is_embargoed": False,
                "status": "public",
                "files": [
                    {
                        "id": 8001,
                        "name": "supplementary_data.rar",
                        "size": len(valid_rar5),
                        "computed_md5": rar_md5,
                        "is_link_only": False,
                        "download_url": "https://ndownloader.figshare.com/files/8001",
                    },
                    {
                        "id": 8002,
                        "name": "peer_review_file.pdf",
                        "size": len(review_pdf),
                        "computed_md5": review_md5,
                        "is_link_only": False,
                        "download_url": "https://ndownloader.figshare.com/files/8002",
                    },
                ],
            }
        raw = json.dumps(payload).encode("utf-8")
        return payload, hashlib.sha256(raw).hexdigest()

    monkeypatch.setattr(supplement_figshare, "_read_json", _fake_figshare_read_json)

    # Force public HTTP routes to fall back to real SupplementBrowserTransport.
    monkeypatch.setattr(
        sup_mod,
        "retrieve_page",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("require_browser_page")),
    )
    monkeypatch.setattr(
        sup_mod,
        "_retrieve_official_file",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("require_browser_file")),
    )

    # Track CdpDownloadCapture sessions to verify non-reset close().
    cdp_sessions = []
    capture_instances = []
    orig_capture = downloads_mod.CdpDownloadCapture

    class _TrackedSiCapture(orig_capture):
        def __init__(self, context, out_dir):
            super().__init__(context, out_dir)
            capture_instances.append(self)

    monkeypatch.setattr(downloads_mod, "CdpDownloadCapture", _TrackedSiCapture)
    from aletheia_nexus.services import supplements_browser as sup_browser_mod

    monkeypatch.setattr(sup_browser_mod, "CdpDownloadCapture", _TrackedSiCapture)

    class _SiCdpSession:
        def __init__(self, context, *, target_id="target-0"):
            self.context = context
            self.target_id = target_id
            self.handlers = {}
            self.commands = []
            self.detached = False

        def on(self, event, callback):
            self.handlers.setdefault(event, []).append(callback)

        def send(self, method, params=None):
            params = dict(params or {})
            self.commands.append((method, params))
            if method == "Target.getBrowserContexts":
                return {"browserContextIds": ["ctx-si"]}
            if method == "Target.getTargetInfo":
                return {
                    "targetInfo": {
                        "targetId": self.target_id,
                        "browserContextId": "ctx-si",
                    }
                }
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-si"}}}
            if method == "Target.createTarget":
                tid = f"bg-{len(self.context.pages) + 1}"
                bg = _SiPage(self.context, target_id=tid)
                self.context.pages.append(bg)
                return {"targetId": tid}
            return {}

        def detach(self):
            self.detached = True

        def emit(self, event, payload):
            for cb in list(self.handlers.get(event, ())):
                cb(payload)

    class _SiPage:
        def __init__(self, context, *, target_id="page-0"):
            self._impl_obj = object()
            self.context = context
            self.target_id = target_id
            self.url = "about:blank"
            self._closed = False
            self._routes = []
            self._handlers = {}
            self.main_frame = SimpleNamespace(url="about:blank")
            self._cdp = _SiCdpSession(context, target_id=target_id)
            self._html = "<html></html>"
            self._title = ""
            self._visible = ""

        def is_closed(self):
            return self._closed

        def close(self):
            self._closed = True

        def wait_for_timeout(self, ms):
            pass

        def route(self, pattern, fn):
            self._routes.append((pattern, fn))

        def unroute(self, pattern, fn=None):
            self._routes = [
                (p, f)
                for p, f in self._routes
                if not (p == pattern and (fn is None or f is fn))
            ]

        def on(self, event, cb):
            self._handlers.setdefault(event, []).append(cb)

        def remove_listener(self, event, cb):
            if event in self._handlers:
                self._handlers[event] = [
                    f for f in self._handlers[event] if f is not cb
                ]

        def title(self):
            return self._title

        def content(self):
            return self._html

        def evaluate(self, expr, arg=None):
            if "CORS_STREAM_BLOCKED" in expr:
                # Simulate cross-origin fetch() TypeError for MP4 streaming -> triggers CDP fallback!
                return {
                    "ok": False,
                    "reason": "CORS_STREAM_BLOCKED",
                    "errorType": "TypeError",
                    "message": "Failed to fetch",
                }
            if "__anResponseStreams" in expr:
                return None
            if "document.documentElement" in expr:
                return [self._title, self.url, self._visible, self._html]
            if "document.body.innerText" in expr:
                return self._visible
            if "document.readyState" in expr:
                return "complete"
            if "document.contentType" in expr:
                return "text/html"
            return None

        def goto(self, url, **kwargs):
            # Run context and page route guards.
            for guard_fn in [
                *([self.context.route_guard] if self.context.route_guard else []),
                *(fn for _, fn in self._routes),
            ]:
                aborted = []

                class _Route:
                    request = SimpleNamespace(
                        url=url,
                        redirected_from=None,
                        is_navigation_request=lambda: True,
                        frame=self.main_frame,
                    )

                    @staticmethod
                    def continue_():
                        pass

                    @staticmethod
                    def fallback():
                        pass

                    @staticmethod
                    def abort(reason=None):
                        aborted.append(reason)

                guard_fn(_Route())
                if aborted:
                    raise RuntimeError(f"Blocked by guard: {aborted[0]}")

            if url == landing_url:
                self.url = landing_url
                self.main_frame.url = landing_url
                self._title = title_p1
                self._visible = "Supplementary Information"
                self._html = malformed_html
                return SimpleNamespace(
                    status=200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    url=landing_url,
                )

            if url == "https://rsci.silverchair-cdn.com/":
                self.url = url
                self.main_frame.url = url
                return SimpleNamespace(
                    status=200,
                    headers={"content-type": "text/html"},
                    url=url,
                )

            if url in payload_by_url:
                body, final_url = payload_by_url[url]
                cap = capture_instances[-1]
                assert cap.active and cap.staging_dir is not None
                guid = f"dl-{len(capture_instances)}"
                dest = cap.staging_dir / guid
                dest.write_bytes(body)
                cap.session.emit(
                    "Browser.downloadWillBegin",
                    {"guid": guid, "url": final_url, "frameId": "frame-si"},
                )
                cap.session.emit(
                    "Browser.downloadProgress",
                    {"guid": guid, "state": "completed", "filePath": str(dest)},
                )
                raise RuntimeError("Download is starting")

            return SimpleNamespace(
                status=404, headers={"content-type": "text/html"}, url=url
            )

    class _SiContext:
        def __init__(self):
            self.pages = [_SiPage(self, target_id="initial-tab")]
            self.browser = _SiBrowser(self)
            self.route_guard = None
            self.handlers = {}

        def set_default_timeout(self, ms):
            pass

        def route(self, pattern, fn):
            self.route_guard = fn

        def on(self, event, fn):
            self.handlers.setdefault(event, []).append(fn)

        def new_cdp_session(self, page):
            return page._cdp

        def new_page(self):
            p = _SiPage(self, target_id=f"fg-{len(self.pages) + 1}")
            self.pages.append(p)
            return p

        def close(self):
            pass

    class _SiBrowser:
        def __init__(self, context):
            self.context = context
            self.contexts = [context]
            self.version = "155.0.0.0"

        def new_browser_cdp_session(self):
            sess = _SiCdpSession(self.context)
            cdp_sessions.append(sess)
            return sess

    class _SiManager:
        def __init__(self, context):
            self._pw = SimpleNamespace(
                chromium=SimpleNamespace(
                    launch_persistent_context=lambda **kw: context,
                    connect_over_cdp=lambda ep, **kw: context.browser,
                )
            )

        def __enter__(self):
            return self._pw

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        browser_mod,
        "_load_playwright",
        lambda: lambda: _SiManager(_SiContext()),
    )
    monkeypatch.setattr(
        browser_mod,
        "normal_browser_endpoint",
        lambda *a, **kw: "http://127.0.0.1:9222",
    )
    monkeypatch.setattr(cdp_relay, "existing_browser_relay", lambda ep: None)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        p1 = make_verified_paper(
            ctx.library,
            doi=doi_p1,
            title=title_p1,
            folder="催化",
        )
        p1_pdf = Path(p1["pdf_path"])
        p1_sidecar = Path(p1["sidecar_path"])
        # Record official source_page_url in sidecar before capturing baseline SHA-256.
        sc_data = json.loads(p1_sidecar.read_text(encoding="utf-8"))
        sc_data["access"] = {"source_page_url": landing_url}
        p1_sidecar.write_text(
            json.dumps(sc_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        p1 = next(
            it
            for it in ctx.library.scan()["items"]
            if Path(it["pdf_path"]).resolve() == p1_pdf.resolve()
        )
        before_p1_pdf_sha = sha256_file(p1_pdf)
        before_p1_sidecar_sha = sha256_file(p1_sidecar)

        # Register P2: verified main PDF missing DOI.
        no_doi_src = tmp_path / "no-doi.pdf"
        _write_blank_pdf(no_doi_src)
        p2 = ctx.library.import_pdf(no_doi_src, title="No DOI Paper", folder="催化")

        job = ctx.jobs.submit(
            "si_acquisition",
            "Chain B 库内关联 SI 核对 / 补取",
            [p1["id"], p2["id"]],
            lambda job_ctx: reacquire_supplements_for_papers(
                ctx,
                [p1["id"], p2["id"]],
                include_peer_review=False,
                browser_profile="si-chain-b",
                context=job_ctx,
            ),
            parameters={"paper_ids": [p1["id"], p2["id"]]},
        )

        # Verify mid-run 4-stage progress while job is RUNNING.
        assert mid_run_started.wait(timeout=5.0)
        mid_snapshot = ctx.jobs.get(job["id"])
        assert mid_snapshot["status"] == "RUNNING"
        mid_stages = {s["name"]: s for s in compute_task_stages(mid_snapshot)}
        assert (
            mid_stages["正文"]["pct"] == 0
            and mid_stages["正文"]["state"] == "不重下正文"
        )
        assert mid_stages["SI"]["pct"] >= 35 and mid_stages["SI"]["tone"] == "primary"
        assert mid_stages["SI"]["state"] == "库内关联 SI 核对 / 补取"
        assert mid_stages["翻译命名"]["pct"] == 0
        assert mid_stages["解析"]["pct"] == 0
        mid_run_continue.set()

        done = wait_job(ctx.jobs, job["id"], timeout=10.0)
        assert done["status"] == "PARTIAL"
        post_stages = {s["name"]: s for s in compute_task_stages(done)}
        assert (
            post_stages["正文"]["pct"] == 0
            and post_stages["正文"]["state"] == "不重下正文"
        )
        assert post_stages["SI"]["tone"] == "warn"
        assert (
            post_stages["翻译命名"]["pct"] == 0
            and post_stages["翻译命名"]["state"] == "保留原名"
        )
        assert (
            post_stages["解析"]["pct"] == 0 and post_stages["解析"]["state"] == "未请求"
        )

        result = done["result"]
        assert result["main_status_unchanged"] is True
        r1, r2 = result["items"]
        assert r1["paper_id"] == p1["id"]
        assert r2["paper_id"] == p2["id"]
        assert r2["status"] == "SKIPPED" and r2["reason"] == "missing_doi"

        # Verify P1 valid SI delivery: MP4 (via CORS -> CDP fallback), RAR5 (header_verified_only + dedup),
        # encrypted PDF (parseable=False, encrypted_or_empty_pdf), and negative stubs cleanly rejected.
        si_dir = p1_pdf.parent / "SI"
        saved_items = [it for it in r1["items"] if it["status"] == "SAVED"]
        failed_items = [it for it in r1["items"] if it["status"] == "FAILED"]

        saved_suffixes = {Path(it["path"]).suffix.lower() for it in saved_items}
        assert {".mp4", ".rar", ".pdf"} <= saved_suffixes
        assert any(
            it.get("integrity_depth") == "header_verified_only"
            and Path(it["path"]).suffix.lower() == ".rar"
            for it in saved_items
        )
        assert len(list(si_dir.glob("*.rar"))) == 1
        assert any(
            it.get("parseable") is False
            and it.get("unparseable_reason") == "encrypted_or_empty_pdf"
            for it in saved_items
        )
        assert {it.get("error") for it in failed_items} >= {
            "invalid_media_attachment",
            "invalid_compressed_attachment",
        }
        assert any(
            d.get("status") == "BROWSER_MEDIA_STREAM_CORS_BLOCKED"
            and d.get("reason") == "CORS_STREAM_BLOCKED"
            for d in r1.get("diagnostics", [])
        )
        assert any(
            d.get("status") == "DUPLICATE_ATTACHMENT_CONTENT"
            for d in r1.get("diagnostics", [])
        )
        assert any(
            d.get("status") == "PEER_REVIEW_EXCLUDED" for d in r1.get("diagnostics", [])
        )

        # Verify CdpDownloadCapture detached WITHOUT Browser.setDownloadBehavior(behavior="default").
        download_cdp = [
            s
            for s in cdp_sessions
            if any(m == "Browser.setDownloadBehavior" for m, _ in s.commands)
        ]
        assert download_cdp
        for sess in download_cdp:
            assert sess.detached is True
            assert not any(
                m == "Browser.setDownloadBehavior" and p.get("behavior") == "default"
                for m, p in sess.commands
            )

        # Verify atomic SI inventory persisted with MATCHED manifest status.
        inv_path = Path(r1["inventory_path"])
        assert inv_path == si_dir / "json" / f"{p1_pdf.stem}.si-inventory.json"
        inv_payload = json.loads(inv_path.read_text(encoding="utf-8"))
        assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"
        assert any(
            e["delivery"].get("status") == "REUSED"
            and e["source_url"].endswith("/archive-alias.rar")
            for e in inv_payload["entries"]
        )
        assert len(inv_payload["manifests"]) == 1
        assert inv_payload["manifests"][0]["status"] == "MATCHED"
        assert inv_payload["manifests"][0]["delivered_count"] == 1
        assert inv_payload["manifests"][0]["excluded_count"] == 1

        # Verify MATCHED_ALL_EXCLUDED when all manifest candidates are excluded.
        all_excl_inv = {
            "doi": doi_p1,
            "sources": [],
            "manifests": [
                {
                    "id": "figshare:999:v1",
                    "scope": "OFFICIAL_RECORD_VERSION",
                    "expected_count": 1,
                    "listing_complete": True,
                    "candidate_ids": ["sic_only_review"],
                }
            ],
            "entries": [
                {
                    "id": "sic_only_review",
                    "role": "PEER_REVIEW",
                    "source_url": "https://ndownloader.figshare.com/files/999",
                    "source_url_sha256": "0" * 64,
                    "label": "Peer Review File",
                    "sources": ["publisher_manifest"],
                }
            ],
            "discovery": {"issues": []},
        }
        reconciled_all_excl = supplement_inventory.reconcile_delivery(
            all_excl_inv, (), excluded_roles=("PEER_REVIEW",)
        )
        assert reconciled_all_excl["manifests"][0]["status"] == "MATCHED_ALL_EXCLUDED"

        # Verify P1 main PDF & .acquisition.json SHA-256 unchanged and no temp/staging files remain.
        assert sha256_file(p1_pdf) == before_p1_pdf_sha
        assert sha256_file(p1_sidecar) == before_p1_sidecar_sha
        validate_parser_input(p1_pdf)
        assert not list(si_dir.rglob("*.part"))
        assert not list(si_dir.rglob("*.crdownload"))
        if (si_dir / "_browser-downloads").exists():
            assert not [
                p for p in (si_dir / "_browser-downloads").rglob("*") if p.is_file()
            ]

        # Verify acquisition_recovery classifies a genuine checked zero-SI paper as COMPLETE (can_retry=False).
        acq_service = ctx.acquisition
        doi_zero = "10.1000/chain-b-checked-zero-si"
        title_zero = "Chain B Checked Zero SI"
        zero_row = make_verified_paper(
            ctx.library,
            doi=doi_zero,
            title=title_zero,
            folder="催化-zero",
            filename="zero_si.pdf",
        )
        p_zero_pdf = Path(zero_row["pdf_path"])
        p_zero_checked = validate_parser_input(p_zero_pdf)
        zero_si_json_dir = p_zero_pdf.parent / "SI" / "json"
        zero_si_json_dir.mkdir(parents=True, exist_ok=True)
        zero_inv_path = zero_si_json_dir / f"{p_zero_pdf.stem}.si-inventory.json"
        zero_inv_path.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/supplement-inventory/v1",
                    "doi": doi_zero,
                    "discovery": {"status": "CHECKED", "issues": []},
                    "delivery": {
                        "status": "NOT_DELIVERED",
                        "all_selected_candidates_delivered": False,
                    },
                    "counts": {"discovered_candidates": 0, "unique_delivered_files": 0},
                    "sources": [],
                    "manifests": [],
                    "entries": [],
                }
            ),
            encoding="utf-8",
        )
        req_dict = {"doi": doi_zero, "title": title_zero, "folder": "催化-zero"}
        req_batch_key = normalize_request(req_dict).batch_key
        cp_path = acq_service.state_dir / "checked-si-not-found.checkpoint.json"
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        cp_path.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                    "records": {
                        req_batch_key: {
                            "doi": doi_zero,
                            "status": "VERIFIED",
                            "verified_path": str(p_zero_pdf),
                            "sha256": p_zero_checked.pdf_sha256,
                            "sidecar_sha256": p_zero_checked.sidecar_sha256,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        checked_zero_job = {
            "id": "job-si-not-found",
            "kind": "acquisition",
            "status": "COMPLETED",
            "parameters": {
                "library": str(ctx.library.root),
                "requests": [req_dict],
                "options": {"include_si": True},
            },
            "records": [],
            "result": {
                "checkpoint": str(cp_path),
                "items": [
                    {
                        "request": req_dict,
                        "status": "VERIFIED",
                        "main_status": "VERIFIED",
                        "si_status": "SI_NOT_FOUND",
                        "supplements": {
                            "status": "SI_NOT_FOUND",
                            "inventory_path": str(zero_inv_path),
                            "truncated": False,
                            "inventory": {"discovery": {"status": "CHECKED"}},
                        },
                    }
                ],
            },
        }
        preview = recovery_preview(checked_zero_job, acq_service)
        assert preview["rows"][0]["category"] == "COMPLETE"
        assert preview["rows"][0]["can_retry"] is False


def test_reacquire_supplements_task_manager_rejects_legacy_corrupt_si_and_preserves_history(
    tmp_path, monkeypatch
):
    import hashlib
    import json

    from an_testkit.library import make_verified_paper
    from an_testkit.pdf import pdf_bytes
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )

    valid_mp4 = mp4_bytes()
    valid_pdf = pdf_bytes(title="Valid Legacy PDF SI")
    legacy_bad_mp4 = b"AUDIT_SYNTHETIC_NOT_A_MOVIE"
    legacy_bad_rar = b"Rar!\x1a\x07\x01\x00"

    doi = "10.1000/task-legacy-si"
    page_url = "https://www.nature.com/articles/task-legacy-si"
    mp4_url = "https://www.nature.com/files/movie.mp4"
    rar_url = "https://www.nature.com/files/archive.rar"
    pdf_url = "https://www.nature.com/files/guide.pdf"

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.lease
        paper = make_verified_paper(
            ctx.library, doi=doi, title="Task Legacy SI Paper", folder="催化"
        )
        p_pdf = Path(paper["pdf_path"])
        p_sidecar = Path(paper["sidecar_path"])
        main = validate_parser_input(p_pdf)
        si_dir = p_pdf.parent / "SI"
        (si_dir / "json").mkdir(parents=True, exist_ok=True)

        def seed_legacy(
            slot: int, ext: str, body: bytes, url: str
        ) -> tuple[Path, Path]:
            fpath = si_dir / f"{p_pdf.stem}__SI-{slot:02d}{ext}"
            fpath.write_bytes(body)
            rpath = si_dir / "json" / f"{fpath.name}.attachment.json"
            rpath.write_text(
                json.dumps(
                    {
                        "schema": sup_mod._SCHEMA,
                        "role": "SUPPLEMENT",
                        "status": "SAVED",
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "parent": {
                            "article_id": main.article_id,
                            "pdf_sha256": main.pdf_sha256,
                            "sidecar_sha256": main.sidecar_sha256,
                        },
                        "source_url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                        "validation": {"parseable": False},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            return fpath, rpath

        old_mp4, old_mp4_rec = seed_legacy(1, ".mp4", legacy_bad_mp4, mp4_url)
        old_rar, old_rar_rec = seed_legacy(2, ".rar", legacy_bad_rar, rar_url)
        old_pdf, old_pdf_rec = seed_legacy(3, ".pdf", valid_pdf, pdf_url)
        snapshots = {
            p: p.read_bytes()
            for p in (
                p_pdf,
                p_sidecar,
                old_mp4,
                old_mp4_rec,
                old_rar,
                old_rar_rec,
                old_pdf,
                old_pdf_rec,
            )
        }

        html = (
            f'<meta name="citation_doi" content="{doi}">'
            '<a href="/files/movie.mp4">Supplementary Movie 1</a>'
            '<a href="/files/archive.rar">Supplementary File 2</a>'
            '<a href="/files/guide.pdf">Supplementary Information 3</a>'
        )
        upstream = {
            mp4_url: valid_mp4,
            rar_url: legacy_bad_rar,  # Still truncated upstream!
        }
        calls = []

        def fake_page_fetch(url, **_):
            return SimpleNamespace(text=html, final_url=page_url, body_truncated=False)

        def fake_file_fetch(url, output_dir, **_):
            calls.append(url)
            part = Path(output_dir) / f"dl-{len(calls)}.part"
            body = upstream[url]
            part.write_bytes(body)
            return SimpleNamespace(
                local_path=part,
                sha256=hashlib.sha256(body).hexdigest(),
                final_url=url,
            )

        orig_acquire = sup_mod.acquire_supplements
        monkeypatch.setattr(
            sup_mod,
            "acquire_supplements",
            lambda mpdf, **kw: orig_acquire(
                mpdf,
                **{k: v for k, v in kw.items() if k != "browser_session"},
                page_urls=[page_url],
                page_fetch=fake_page_fetch,
                file_fetch=fake_file_fetch,
            ),
        )

        job = ctx.jobs.submit(
            "si_acquisition",
            "Legacy SI 升级校验",
            [paper["id"]],
            lambda job_ctx: reacquire_supplements_for_papers(
                ctx, [paper["id"]], context=job_ctx
            ),
            parameters={"paper_ids": [paper["id"]]},
        )
        done = wait_job(ctx.jobs, job["id"], timeout=10.0)
        assert done["status"] == "PARTIAL"
        r1 = done["result"]["items"][0]
        assert r1["status"] == "PARTIAL"
        assert calls == [mp4_url, rar_url]  # Valid legacy PDF was NOT re-downloaded.

        assert any(
            it["status"] == "SAVED"
            and Path(it["path"]) != old_mp4
            and Path(it["path"]).suffix == ".mp4"
            for it in r1["items"]
        )
        assert any(
            it["status"] == "FAILED"
            and it.get("error") == "invalid_compressed_attachment"
            for it in r1["items"]
        )
        assert any(
            it["status"] == "REUSED"
            and Path(it["path"]) == old_pdf
            and it["parseable"] is True
            for it in r1["items"]
        )
        assert any(
            d["status"] == "LEGACY_ATTACHMENT_VALIDATION_FAILED"
            for d in r1.get("diagnostics", [])
        )
        assert {p: p.read_bytes() for p in snapshots} == snapshots
        validate_parser_input(p_pdf)


def test_acquisition_worker_on_item_uses_pump_bound_context_and_reacquire_pumps_checkpoints(
    tmp_path, monkeypatch
):
    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import browser as browser_mod
    from aletheia_nexus.workbench import acquisition as acq_mod
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )

    library = LibraryService(tmp_path / "library")
    paper = make_verified_paper(
        library, doi="10.1000/pump-wf", title="Pump Workflow Paper", folder="催化"
    )
    acq_service = acq_mod.AcquisitionService(library.root, library=library)

    pumps_seen = []

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, seconds=0.25):
            return None

    class FakeContext:
        def checkpoint(self, *, pump=None):
            pumps_seen.append(pump)

        def should_skip(self, *_):
            return False

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

    monkeypatch.setattr(acq_mod, "BrowserSession", FakeSession)
    monkeypatch.setattr(
        acq_mod,
        "acquire_full_text_batch_maximized",
        lambda papers, **kw: SimpleNamespace(
            items=[
                SimpleNamespace(
                    status="VERIFIED",
                    result=None,
                    verified_path=paper["pdf_path"],
                    attempts=1,
                    error=None,
                    resumed=False,
                    elapsed_seconds=0.01,
                    doi=papers[0].doi,
                )
            ]
        ),
    )

    ctx = SimpleNamespace(
        library=library,
        acquisition=acq_service,
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    processor = AcquisitionPostprocessor(ctx)
    report = processor.worker(
        [{"doi": "10.1000/pump-wf", "folder": "催化"}],
        {"public_only": False, "browser_enabled": True, "include_si": False},
        {"template": ""},
    )(FakeContext())
    assert report["status"] == "COMPLETED"
    # Includes AcquisitionService boundary checkpoints AND acquisition_workflow on_item checkpoint!
    assert len(pumps_seen) >= 3
    assert all(p is not None and p.__name__ == "pump_events" for p in pumps_seen)

    # Also verify reacquire_supplements_for_papers passes session.pump_events & allow_fake_ip
    reacq_pumps = []
    si_kwargs = []

    class ReacqContext:
        def checkpoint(self, *, pump=None):
            reacq_pumps.append(pump)

        def should_skip(self, *_):
            return False

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

    monkeypatch.setattr(browser_mod, "BrowserSession", FakeSession)
    monkeypatch.setattr(
        sup_mod,
        "acquire_supplements",
        lambda *a, **kw: (
            si_kwargs.append(kw)
            or {"status": "SI_NOT_FOUND", "items": [], "errors": []}
        ),
    )
    reacquire_supplements_for_papers(
        ctx,
        [paper["id"]],
        browser_profile="reacq-profile",
        allow_fake_ip=True,
        context=ReacqContext(),
    )
    assert len(reacq_pumps) == 2
    assert all(p is not None and p.__name__ == "pump_events" for p in reacq_pumps)

    assert si_kwargs and si_kwargs[0]["allow_fake_ip"] is True


def test_r4_post_rename_verify_bound_supplements_catches_si_tamper(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench import acquisition as acq_mod
    from aletheia_nexus.workbench import supplements as sup_mod

    library = LibraryService(tmp_path / "library")
    paper = make_verified_paper(
        library, doi="10.1000/r4-post-rename", title="Rename Verify", folder="催化"
    )
    acq_service = acq_mod.AcquisitionService(library.root, library=library)

    monkeypatch.setattr(
        acq_mod,
        "acquire_full_text_batch_maximized",
        lambda papers, **kw: SimpleNamespace(
            items=[
                SimpleNamespace(
                    status="VERIFIED",
                    result=None,
                    verified_path=paper["pdf_path"],
                    attempts=1,
                    error=None,
                    resumed=False,
                    elapsed_seconds=0.01,
                    doi=papers[0].doi,
                )
            ]
        ),
    )

    def fake_si(main_pdf, *, library=None, **_):
        mp = Path(main_pdf)
        src_obj = validate_parser_input(mp)
        si_dir = mp.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{mp.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,2\n", encoding="utf-8")
        sha = sha256_file(si_file)
        rc = _receipt_path(si_file)
        rc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": sha,
                    "parent": {
                        "doi": src_obj.doi,
                        "pdf_sha256": src_obj.pdf_sha256,
                        "article_id": src_obj.article_id,
                        "sidecar_sha256": src_obj.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        if library is not None:
            library.register_attachment(
                mp, si_file, role="SUPPLEMENT", source_record=rc
            )
        inv_p = si_json / f"{mp.stem}.si-inventory.json"
        inv_obj = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": src_obj.doi,
            "parent_sha256": src_obj.pdf_sha256,
            "discovery": {"status": "CHECKED", "issues": []},
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": True,
            },
            "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
            "sources": [{"id": "article", "status": "DISCOVERED"}],
            "entries": [
                {
                    "id": "e1",
                    "role": "SUPPLEMENT",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_file),
                        "sha256": sha,
                        "source_record": str(rc),
                    },
                }
            ],
        }
        inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
        return {
            "status": "COMPLETED",
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(si_file),
                    "sha256": sha,
                    "source_record": str(rc),
                }
            ],
            "inventory_path": str(inv_p),
            "inventory_persisted": True,
            "inventory": inv_obj,
            "errors": [],
            "truncated": False,
        }

    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si)
    orig_exec_rename = library.execute_rename

    def spy_exec_rename(preview):
        res = orig_exec_rename(preview)
        for si_csv in library.root.rglob("*__SI-*.csv"):
            si_csv.write_bytes(b"corrupted_after_rename\n")
        return res

    monkeypatch.setattr(library, "execute_rename", spy_exec_rename)
    ctx = SimpleNamespace(
        library=library,
        acquisition=acq_service,
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    report = AcquisitionPostprocessor(ctx).worker(
        [{"doi": "10.1000/r4-post-rename", "folder": "催化"}],
        {"include_si": True},
        {"template": "{title_original}", "auto_parse": False},
    )(
        SimpleNamespace(
            checkpoint=lambda **_: None,
            should_skip=lambda *_: False,
            progress=lambda *a, **k: None,
            record=lambda *a, **k: None,
        )
    )
    assert report["status"] != "COMPLETED"
    assert report["items"][0]["needs_review"] is True


def test_r4_reacquire_supplements_for_papers_batch_end_verifies_earlier_papers(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import browser as browser_mod
    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )

    library = LibraryService(tmp_path / "library")
    p1 = make_verified_paper(
        library, doi="10.1000/r4-reacq-1", title="Reacq 1", folder="A"
    )
    p2 = make_verified_paper(
        library, doi="10.1000/r4-reacq-2", title="Reacq 2", folder="A"
    )

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, seconds=0.25):
            return None

    monkeypatch.setattr(browser_mod, "BrowserSession", FakeSession)
    p1_si_holder: list[Path] = []

    def fake_si(main_pdf, *, library=None, **_):
        mp = Path(main_pdf)
        if mp.resolve() == Path(p2["pdf_path"]).resolve() and p1_si_holder:
            p1_si_holder[0].write_bytes(b"corrupted_during_p2\n")
        src_obj = validate_parser_input(mp)
        si_dir = mp.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{mp.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,2\n", encoding="utf-8")
        sha = sha256_file(si_file)
        rc = _receipt_path(si_file)
        rc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": sha,
                    "parent": {
                        "doi": src_obj.doi,
                        "pdf_sha256": src_obj.pdf_sha256,
                        "article_id": src_obj.article_id,
                        "sidecar_sha256": src_obj.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        if library is not None:
            library.register_attachment(
                mp, si_file, role="SUPPLEMENT", source_record=rc
            )
        inv_p = si_json / f"{mp.stem}.si-inventory.json"
        inv_obj = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": src_obj.doi,
            "parent_sha256": src_obj.pdf_sha256,
            "discovery": {"status": "CHECKED", "issues": []},
            "delivery": {
                "status": "COMPLETED",
                "all_selected_candidates_delivered": True,
            },
            "counts": {"discovered_candidates": 1, "unique_delivered_files": 1},
            "sources": [{"id": "article", "status": "DISCOVERED"}],
            "entries": [
                {
                    "id": "e1",
                    "role": "SUPPLEMENT",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_file),
                        "sha256": sha,
                        "source_record": str(rc),
                    },
                }
            ],
        }
        inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
        if mp.resolve() == Path(p1["pdf_path"]).resolve():
            p1_si_holder.append(si_file)
        return {
            "status": "COMPLETED",
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(si_file),
                    "sha256": sha,
                    "source_record": str(rc),
                }
            ],
            "inventory_path": str(inv_p),
            "inventory_persisted": True,
            "inventory": inv_obj,
            "errors": [],
            "truncated": False,
        }

    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si)
    ctx = SimpleNamespace(
        library=library,
        acquisition=SimpleNamespace(),
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    out = reacquire_supplements_for_papers(ctx, [p1["id"], p2["id"]])
    assert out["status"] != "COMPLETED"
    assert out["needs_review"] is True
    by_id = {it["paper_id"]: it for it in out["items"]}
    assert by_id[p1["id"]]["needs_review"] is True
    assert by_id[p2["id"]]["status"] == "COMPLETED"


def test_r4_challenger1_reacquire_batch_end_catches_partial_main_and_si_degradation(
    tmp_path, monkeypatch
):
    import json

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import browser as browser_mod
    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench import supplements as sup_mod
    from aletheia_nexus.workbench.acquisition_workflow import (
        reacquire_supplements_for_papers,
    )

    class FakeSession:
        def __init__(self, config):
            self.config = config
            self.connection_diagnostic = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pump_events(self, seconds=0.25):
            return None

    monkeypatch.setattr(browser_mod, "BrowserSession", FakeSession)

    # Subcase A: p1 returns PARTIAL, p2 tampers p1's main PDF on disk
    lib_a = LibraryService(tmp_path / "lib_a")
    p1_a = make_verified_paper(
        lib_a, doi="10.1000/c1-reacq-main1", title="C1 Main 1", folder="A"
    )
    p2_a = make_verified_paper(
        lib_a, doi="10.1000/c1-reacq-main2", title="C1 Main 2", folder="A"
    )
    recorded_a: list[tuple[str, str]] = []

    def fake_si_a(main_pdf, **_):
        mp = Path(main_pdf)
        if mp.resolve() == Path(p2_a["pdf_path"]).resolve():
            Path(p1_a["pdf_path"]).write_bytes(b"tampered_main_pdf")
            return {"status": "SI_NOT_FOUND", "items": [], "errors": []}
        return {
            "status": "PARTIAL",
            "items": [],
            "errors": [{"status": "NETWORK_ERROR"}],
        }

    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si_a)
    ctx_a = SimpleNamespace(library=lib_a)
    rec_ctx_a = SimpleNamespace(
        checkpoint=lambda **_: None,
        should_skip=lambda *_: False,
        progress=lambda *a, **k: None,
        record=lambda pid, st, **kw: recorded_a.append((pid, st)),
    )
    out_a = reacquire_supplements_for_papers(
        ctx_a, [p1_a["id"], p2_a["id"]], context=rec_ctx_a
    )
    assert out_a["needs_review"] is True
    by_id_a = {it["paper_id"]: it for it in out_a["items"]}
    assert by_id_a[p1_a["id"]]["status"] == "NEEDS_REVIEW"
    assert by_id_a[p1_a["id"]]["needs_review"] is True
    assert recorded_a[-1] == (p1_a["id"], "NEEDS_REVIEW")

    # Subcase B: p1 returns PARTIAL with saved SI receipt, p2 deletes p1's receipt
    lib_b = LibraryService(tmp_path / "lib_b")
    p1_b = make_verified_paper(
        lib_b, doi="10.1000/c1-reacq-si1", title="C1 SI 1", folder="B"
    )
    p2_b = make_verified_paper(
        lib_b, doi="10.1000/c1-reacq-si2", title="C1 SI 2", folder="B"
    )
    p1_rc_b: list[Path] = []

    def fake_si_b(main_pdf, *, library=None, **_):
        mp = Path(main_pdf)
        if mp.resolve() == Path(p2_b["pdf_path"]).resolve() and p1_rc_b:
            p1_rc_b[0].unlink()
            return {"status": "SI_NOT_FOUND", "items": [], "errors": []}
        src_obj = validate_parser_input(mp)
        si_dir = mp.parent / "SI"
        si_json = si_dir / "json"
        si_json.mkdir(parents=True, exist_ok=True)
        si_file = si_dir / f"{mp.stem}__SI-01.csv"
        si_file.write_text("k,v\n1,2\n", encoding="utf-8")
        sha = sha256_file(si_file)
        rc = _receipt_path(si_file)
        rc.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/attachment-source/v1",
                    "role": "SUPPLEMENT",
                    "sha256": sha,
                    "parent": {
                        "doi": src_obj.doi,
                        "pdf_sha256": src_obj.pdf_sha256,
                        "article_id": src_obj.article_id,
                        "sidecar_sha256": src_obj.sidecar_sha256,
                    },
                }
            ),
            encoding="utf-8",
        )
        if library is not None:
            library.register_attachment(
                mp, si_file, role="SUPPLEMENT", source_record=rc
            )
        inv_p = si_json / f"{mp.stem}.si-inventory.json"
        inv_obj = {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": src_obj.doi,
            "parent_sha256": src_obj.pdf_sha256,
            "discovery": {"status": "CHECKED", "issues": []},
            "delivery": {
                "status": "PARTIAL",
                "all_selected_candidates_delivered": False,
            },
            "counts": {"discovered_candidates": 2, "unique_delivered_files": 1},
            "sources": [{"id": "article", "status": "DISCOVERED"}],
            "entries": [
                {
                    "id": "e1",
                    "role": "SUPPLEMENT",
                    "delivery": {
                        "status": "SAVED",
                        "path": str(si_file),
                        "sha256": sha,
                        "source_record": str(rc),
                    },
                },
                {"id": "e2", "role": "SUPPLEMENT", "delivery": {"status": "FAILED"}},
            ],
        }
        inv_p.write_text(json.dumps(inv_obj), encoding="utf-8")
        p1_rc_b.append(rc)
        return {
            "status": "PARTIAL",
            "items": [
                {
                    "status": "SAVED",
                    "role": "SUPPLEMENT",
                    "path": str(si_file),
                    "sha256": sha,
                    "source_record": str(rc),
                },
                {"status": "FAILED", "role": "SUPPLEMENT", "error": "NETWORK_ERROR"},
            ],
            "inventory_path": str(inv_p),
            "inventory_persisted": True,
            "inventory": inv_obj,
            "errors": [{"status": "FAILED"}],
            "truncated": False,
        }

    monkeypatch.setattr(sup_mod, "acquire_supplements", fake_si_b)
    out_b = reacquire_supplements_for_papers(
        SimpleNamespace(library=lib_b), [p1_b["id"], p2_b["id"]]
    )
    assert out_b["needs_review"] is True
    by_id_b = {it["paper_id"]: it for it in out_b["items"]}
    assert by_id_b[p1_b["id"]]["status"] == "NEEDS_REVIEW"
    assert by_id_b[p1_b["id"]]["needs_review"] is True
    assert by_id_b[p1_b["id"]]["items"][0]["status"] == "NEEDS_REVIEW"


def test_process_item_uses_targeted_lookup_without_full_library_scan(
    tmp_path, monkeypatch
):
    from an_testkit.library import make_verified_paper

    library = LibraryService(tmp_path / "library")
    papers = [
        make_verified_paper(
            library.root,
            doi=f"10.1000/batch-{idx}",
            title=f"Batch Paper {idx}",
            folder="催化",
        )
        for idx in range(3)
    ]

    monkeypatch.setattr(
        library,
        "scan",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("process_item must not call library.scan()")
        ),
    )

    from aletheia_nexus.workbench.acquisition_workflow import acquisition_worker

    def fake_acq_run(requests, options, *, context=None, on_item=None, **kwargs):
        out = []
        for p in papers:
            row = {
                "id": p["id"],
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "pdf_path": p["pdf_path"],
                "request": {"title": p["title"]},
            }
            out.append(on_item(row, context=context) if on_item else row)
        return {"status": "COMPLETED", "items": out}

    class StubCtx:
        def checkpoint(self):
            pass

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

        def should_skip(self, *_args):
            return False

    ctx = SimpleNamespace(
        library=library,
        acquisition=SimpleNamespace(run=fake_acq_run),
        translation=SimpleNamespace(),
        research=SimpleNamespace(),
    )
    report = acquisition_worker(
        ctx,
        [{"title": p["title"]} for p in papers],
        {"include_si": False},
        {"auto_parse": False, "title_translation": {"enabled": False}},
    )(StubCtx())
    assert report["status"] == "COMPLETED"
    assert [r["paper_id"] for r in report["items"]] == [p["id"] for p in papers]


def test_import_without_a_registered_paper_reports_failure_and_safe_recovery(tmp_path):
    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.core.diagnostics import project_task_for_diagnostics
    from aletheia_nexus.workbench.task_view import task_rows

    empty = tmp_path / "empty.pdf"
    PdfWriter().write(str(empty))
    protected = tmp_path / "protected.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=180, height=240)
    writer.encrypt("fixture")
    writer.write(str(protected))
    paths = [tmp_path / "moved.pdf", protected, empty]
    with workbench_app_context(tmp_path / "app") as app:
        ctx = app.lease
        job = ctx.jobs.submit(
            "import",
            "导入本地 PDF",
            [{"path": str(p)} for p in paths],
            import_papers_worker(ctx, paths),
        )
        done = wait_job(ctx.jobs, job["id"])
        assert done["status"] == done["result"]["status"] == "FAILED"
        missing, encrypted, blank = task_rows(done)
        assert "重新选择文件" in missing["reason"]
        assert "密码" in encrypted["reason"]
        assert "没有可读取的页面" in blank["reason"]
        assert project_task_for_diagnostics(done)["import_error_counts"] == {
            "IMPORT_FILE_MISSING": 1,
            "IMPORT_PDF_ENCRYPTED": 1,
            "IMPORT_PDF_EMPTY": 1,
        }
        assert not ctx.library.scan()["items"]


def test_import_papers_worker_cleans_staged_uploads_and_respects_symlink_safety(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    uploads_root = workspace / "uploads"
    stage_ok = uploads_root / "batch-1"
    stage_fail = uploads_root / "batch-2"
    stage_ok.mkdir(parents=True)
    stage_fail.mkdir(parents=True)

    staged_pdf = _write_blank_pdf(stage_ok / "uploaded.pdf")
    staged_bad = stage_fail / "corrupt.pdf"
    staged_bad.write_bytes(b"not a pdf")
    external_pdf = _write_blank_pdf(tmp_path / "external_user_file.pdf")

    library = LibraryService(tmp_path / "library")
    ctx = SimpleNamespace(
        library=library,
        workspace=workspace,
        translation=SimpleNamespace(),
    )

    class Ctx:
        def checkpoint(self):
            pass

        def progress(self, *args, **kwargs):
            pass

        def should_skip(self, *_args):
            return False

        def record(self, *args, **kwargs):
            pass

    # Mixed success + failure cleans up both staged files & empty UUID dirs, preserves external & uploads root
    report = import_papers_worker(
        ctx, [staged_pdf, staged_bad, external_pdf], folder="导入"
    )(Ctx())
    assert report["status"] == "PARTIAL"
    from aletheia_nexus.workbench.task_view import task_rows

    saved, failed, _ = task_rows({"kind": "import", "result": report})
    assert saved["paper_id"] == report["items"][0]["paper"]["id"]
    assert saved["folder"] == "导入"
    assert failed["errors"][0]["code"] == "IMPORT_PDF_UNREADABLE"
    assert "重新下载" in failed["reason"]
    assert failed["raw_item"] == report["items"][1]
    assert not staged_pdf.exists()
    assert not staged_bad.exists()
    assert not stage_ok.exists()
    assert not stage_fail.exists()
    assert uploads_root.is_dir()
    assert external_pdf.is_file()

    # Symlink / reparse safety: never follow symlinked dir/file to unlink outside uploads_root
    stage_link_dir = uploads_root / "linked-dir"
    stage_link_dir.mkdir()
    secret_outside = tmp_path / "outside-secret.pdf"
    _write_blank_pdf(secret_outside)
    linked_staged = stage_link_dir / "trap.pdf"
    linked_staged.write_bytes(b"placeholder")
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self == stage_link_dir else orig_is_symlink(self),
    )
    import_papers_worker(ctx, [linked_staged], folder="导入")(Ctx())
    assert linked_staged.exists()
    assert secret_outside.is_file()
