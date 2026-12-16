"""R3 P0/P1 regression tests for NiceGUI 3.x ``UploadEventArguments``, NTFS/junction hardening, and ``QUploader.reset()``."""

from __future__ import annotations

import asyncio
import inspect
import io
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("nicegui")

from nicegui.elements.upload_files import SmallFileUpload
from nicegui.events import UploadEventArguments

from aletheia_nexus.workbench.messages import error_record
from aletheia_nexus.workbench.web.components.action_guard import (
    read_upload_event,
    sanitize_upload_filename,
    stage_upload_bytes,
)
from tests.an_testkit.library import make_verified_paper
from tests.an_testkit.workbench import workbench_app_context


def _make_ng3_upload_event(
    name: str, data: bytes, content_type: str = "application/octet-stream"
) -> UploadEventArguments:
    return UploadEventArguments(
        sender=SimpleNamespace(),
        client=SimpleNamespace(),
        file=SmallFileUpload(name=name, content_type=content_type, _data=data),
    )


def test_r3_read_upload_event_supports_nicegui3_legacy_traversal_and_size_limits(
    tmp_path: Path,
) -> None:
    """UPL-P1-01/02 & UPL-P2-01/02: NiceGUI 3.x events, NTFS ADS/reserved/control chars, junction guard, streaming cap, empty rejection."""
    ev3 = _make_ng3_upload_event(
        "../../evil/dir/manifest.csv", b"\xef\xbb\xbfdoi\n10.1000/a\n", "text/csv"
    )
    fname, payload = asyncio.run(
        read_upload_event(ev3, default_name="fallback.txt", max_bytes=1024)
    )
    assert fname == "manifest.csv"
    assert payload.decode("utf-8-sig") == "doi\n10.1000/a\n"

    # UPL-P1-01: NTFS ADS, reserved Windows device names, NUL/control chars, trailing dots, >255-char names
    assert (
        sanitize_upload_filename("paper.pdf:hidden_ads.exe", default="doc.pdf")
        == "paper.pdf"
    )
    assert sanitize_upload_filename("NUL", default="doc.pdf") == "doc.pdf"
    assert sanitize_upload_filename("CON", default="doc.pdf") == "doc.pdf"
    assert sanitize_upload_filename("NUL.pdf", default="doc.pdf") == "upload_NUL.pdf"
    assert sanitize_upload_filename("COM1.csv", default="doc.csv") == "upload_COM1.csv"
    assert sanitize_upload_filename("paper.pdf...", default="doc.pdf") == "paper.pdf"
    assert sanitize_upload_filename("...", default="doc.pdf") == "doc.pdf"
    assert (
        sanitize_upload_filename("bad\x00name<a|b>?.pdf", default="doc.pdf")
        == "badname_a_b__.pdf"
    )
    assert (
        sanitize_upload_filename(r"C:\Windows\System32\paper.pdf", default="doc.pdf")
        == "paper.pdf"
    )
    long_safe = sanitize_upload_filename("a" * 300 + ".pdf", default="doc.pdf")
    assert len(long_safe) <= 180 and long_safe.endswith(".pdf")

    # UPL-P2-02: Oversized upload rejected via declared size with accurate KiB formatting (never "0 MiB")
    ev_big = _make_ng3_upload_event("huge.pdf", b"0" * 2048, "application/pdf")
    with pytest.raises(ValueError, match="1 KiB") as exc_big:
        asyncio.run(read_upload_event(ev_big, default_name="doc.pdf", max_bytes=1024))
    assert "0 MiB" not in str(exc_big.value)
    assert error_record(exc_big.value)["known"] is True

    # UPL-P2-02: Lying size() stream aborted during iterate() before buffering unbounded chunks
    class LyingStreamFile:
        name = "lying.pdf"
        content_type = "application/pdf"
        yielded = 0

        def size(self) -> int:
            return 10  # lies!

        async def iterate(self, *, chunk_size: int = 1024):
            for _ in range(10):
                self.yielded += 1
                yield b"x" * 600

        async def read(self) -> bytes:
            raise AssertionError("iterate() must be used instead of unbounded read()")

    lying = LyingStreamFile()
    with pytest.raises(ValueError, match="1 KiB"):
        asyncio.run(
            read_upload_event(
                SimpleNamespace(file=lying), default_name="doc.pdf", max_bytes=1024
            )
        )
    assert lying.yielded == 2  # aborted immediately on 2nd 600B chunk!

    # UPL-P2-01: Empty 0-byte upload rejected cleanly with localized known error
    ev_empty = _make_ng3_upload_event("empty.pdf", b"", "application/pdf")
    with pytest.raises(ValueError, match="上传文件为空") as exc_empty:
        asyncio.run(read_upload_event(ev_empty, default_name="doc.pdf"))
    assert error_record(exc_empty.value)["known"] is True

    # Legacy 2.x mock compatibility + bounded stream.read(max_bytes + 1)
    legacy = SimpleNamespace(name="../legacy.txt", content=io.BytesIO(b"10.1000/b\n"))
    legacy.content.seek(4)
    lname, lbytes = asyncio.run(
        read_upload_event(legacy, default_name="fallback.txt", max_bytes=1024)
    )
    assert lname == "legacy.txt"
    assert lbytes == b"10.1000/b\n"

    with pytest.raises(ValueError, match="5 B"):
        asyncio.run(
            read_upload_event(
                SimpleNamespace(name="big.txt", content=io.BytesIO(b"0123456789")),
                default_name="fallback.txt",
                max_bytes=5,
            )
        )

    # Unsupported event type fails explicitly
    with pytest.raises(TypeError):
        asyncio.run(read_upload_event(SimpleNamespace(foo="bar")))

    # UPL-P1-02: Reparse point / NTFS junction on <workspace>/uploads MUST fail closed without writing outside!
    if os.name == "nt":
        ws_j = tmp_path / "ws_junction"
        ws_j.mkdir()
        outside = tmp_path / "outside_victim"
        outside.mkdir()
        uploads_j = ws_j / "uploads"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(uploads_j), str(outside)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            with pytest.raises(ValueError, match="符号链接或越界路径") as exc_j:
                stage_upload_bytes(ws_j, "escape.pdf", b"%PDF-1.4\n%%EOF\n")
            assert error_record(exc_j.value)["known"] is True
            assert list(outside.rglob("*")) == []


def test_r3_all_three_page_upload_handlers_use_nicegui3_upload_event_api(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """Verify acquire manifest upload, acquire local PDF upload (incl. QUploader.reset on clear/submit), non-UTF-8 handling, and library attachment upload."""
    from nicegui import Client, ui

    from aletheia_nexus.workbench.web.pages.acquire import render_acquire_page
    from aletheia_nexus.workbench.web.pages.library import render_library_page

    acquire_src = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "aletheia_nexus"
        / "workbench"
        / "web"
        / "pages"
        / "acquire.py"
    ).read_text(encoding="utf-8")
    library_src = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "aletheia_nexus"
        / "workbench"
        / "web"
        / "pages"
        / "library.py"
    ).read_text(encoding="utf-8")
    assert "e.content" not in acquire_src
    assert "e.content" not in library_src

    with workbench_app_context(tmp_path) as app_ctx:
        make_verified_paper(
            app_ctx.raw_context.library,
            doi="10.1000/r3.upload.paper",
            title="Upload Handler Verification Paper",
        )

        # Render /acquire in a real NiceGUI Client context and invoke both ui.upload handlers!
        client_acq = Client(ui.page("/_test_r3_acquire_uploads"))
        # Leaving a Client context only pops its slot. Leaked clients prevent
        # NiceGUI from creating the default client for subsequent page tests.
        request.addfinalizer(client_acq.delete)
        with client_acq:
            render_acquire_page(app_ctx)
        uploads = [
            el for el in client_acq.elements.values() if isinstance(el, ui.upload)
        ]
        assert len(uploads) == 2

        list_upload = next(
            u for u in uploads if "TXT" in str(u._props.get("label", ""))
        )
        pdf_upload = next(u for u in uploads if "PDF" in str(u._props.get("label", "")))
        assert len(list_upload._upload_handlers) == 1
        assert len(pdf_upload._upload_handlers) == 1

        list_resets: list[str] = []
        pdf_resets: list[str] = []
        orig_list_reset = list_upload.reset
        orig_pdf_reset = pdf_upload.reset
        list_upload.reset = lambda: (list_resets.append("reset"), orig_list_reset())[1]  # type: ignore[method-assign]
        pdf_upload.reset = lambda: (pdf_resets.append("reset"), orig_pdf_reset())[1]  # type: ignore[method-assign]

        # 1a) Invoke manifest upload with real NiceGUI 3.19 UploadEventArguments -> resets uploader
        ev_list = UploadEventArguments(
            sender=list_upload,
            client=client_acq,
            file=SmallFileUpload(
                name="batch_manifest.txt",
                content_type="text/plain",
                _data=b"10.1000/r3.upload.1\n10.1000/r3.upload.2\n",
            ),
        )
        asyncio.run(list_upload._upload_handlers[0](ev_list))
        saved_draft = app_ctx.drafts.load("acquire_input") or {}
        draft_payload = saved_draft.get("data") or saved_draft
        assert "10.1000/r3.upload.1" in str(draft_payload.get("text", ""))
        assert "10.1000/r3.upload.2" in str(draft_payload.get("text", ""))
        assert len(list_resets) == 1

        # 1b) Non-UTF-8 binary manifest raises localized known error AND still resets list_upload (never opens expert dialog)
        ev_bad_utf8 = UploadEventArguments(
            sender=list_upload,
            client=client_acq,
            file=SmallFileUpload(
                name="binary.txt",
                content_type="application/octet-stream",
                _data=b"\xff\xfe\x80\x81\x00\x99",
            ),
        )
        dialogs_before = sum(
            1 for el in client_acq.elements.values() if isinstance(el, ui.dialog)
        )
        asyncio.run(list_upload._upload_handlers[0](ev_bad_utf8))
        dialogs_after = sum(
            1 for el in client_acq.elements.values() if isinstance(el, ui.dialog)
        )
        assert (
            dialogs_after == dialogs_before
        )  # known=True -> toast only, no raw expert modal!
        assert len(list_resets) == 2

        # 2) Invoke local PDF upload -> click "清空列表" -> verify staging removed AND pdf_upload.reset() called!
        pdf_bytes = b"%PDF-1.4\n% minimal staged pdf\n%%EOF\n"
        ev_pdf = UploadEventArguments(
            sender=pdf_upload,
            client=client_acq,
            file=SmallFileUpload(
                name="../escaped/local_sample.pdf",
                content_type="application/pdf",
                _data=pdf_bytes,
            ),
        )
        asyncio.run(pdf_upload._upload_handlers[0](ev_pdf))
        staged_pdfs = list(
            (Path(app_ctx.raw_context.workspace) / "uploads").rglob("local_sample.pdf")
        )
        assert len(staged_pdfs) == 1
        assert staged_pdfs[0].read_bytes() == pdf_bytes

        clear_btn = next(
            el
            for el in client_acq.elements.values()
            if isinstance(el, ui.button)
            and str(el._props.get("label", "")) == "清空列表"
        )
        for listener in clear_btn._event_listeners.values():
            if listener.type == "click":
                cb = inspect.getclosurevars(listener.handler).nonlocals["callback"]
                res = cb()
                if asyncio.iscoroutine(res):
                    asyncio.run(res)
        assert len(pdf_resets) == 1
        assert not list(
            (Path(app_ctx.raw_context.workspace) / "uploads").rglob("local_sample.pdf")
        )

        # Re-upload same filename after clear succeeds cleanly!
        asyncio.run(pdf_upload._upload_handlers[0](ev_pdf))
        assert (
            len(
                list(
                    (Path(app_ctx.raw_context.workspace) / "uploads").rglob(
                        "local_sample.pdf"
                    )
                )
            )
            == 1
        )

        # 3) Render /library with ?paper=<id>, fire initial refresh timer, click "编辑详情 / 传 SI",
        #    and invoke attachment ui.upload with real NiceGUI 3.19 UploadEventArguments
        async def _exercise_library_upload() -> None:
            paper_id = app_ctx.raw_context.library.scan()["items"][0]["id"]
            client_lib = Client(ui.page("/_test_r3_library_uploads"))
            request.addfinalizer(client_lib.delete)
            with client_lib:
                render_library_page(app_ctx, query_params={"paper": paper_id})
                seen_timers: set[int] = set()
                for _ in range(3):
                    pending = [
                        el
                        for el in list(client_lib.elements.values())
                        if isinstance(el, ui.timer) and id(el) not in seen_timers
                    ]
                    if not pending:
                        break
                    for t in pending:
                        seen_timers.add(id(t))
                        res = t.callback()
                        if asyncio.iscoroutine(res):
                            await res
                detail_btns = [
                    el
                    for el in client_lib.elements.values()
                    if isinstance(el, ui.button)
                    and "编辑详情" in str(el._props.get("label", ""))
                ]
                assert len(detail_btns) == 1
                for listener in detail_btns[0]._event_listeners.values():
                    if listener.type == "click":
                        cb = inspect.getclosurevars(listener.handler).nonlocals[
                            "callback"
                        ]
                        res = cb()
                        if asyncio.iscoroutine(res):
                            await res

            lib_uploads = [
                el for el in client_lib.elements.values() if isinstance(el, ui.upload)
            ]
            assert len(lib_uploads) == 1
            att_upload = lib_uploads[0]
            assert len(att_upload._upload_handlers) == 1
            att_resets: list[str] = []
            orig_att_reset = att_upload.reset
            att_upload.reset = lambda: (att_resets.append("reset"), orig_att_reset())[1]  # type: ignore[method-assign]

            csv_bytes = b"sample,eta_mV\nNiFeLDH,245.17\n"
            ev_att = UploadEventArguments(
                sender=att_upload,
                client=client_lib,
                file=SmallFileUpload(
                    name="../nested/uploaded_si.csv",
                    content_type="text/csv",
                    _data=csv_bytes,
                ),
            )
            await att_upload._upload_handlers[0](ev_att)
            assert len(att_resets) == 1
            paper_after = app_ctx.raw_context.library.get(paper_id)
            atts = paper_after.get("attachments") or []
            assert any(
                Path(a["path"]).is_file() and Path(a["path"]).read_bytes() == csv_bytes
                for a in atts
            )
            assert not list(
                (Path(app_ctx.raw_context.workspace) / "uploads").rglob(
                    "uploaded_si.csv"
                )
            )

        asyncio.run(_exercise_library_upload())
