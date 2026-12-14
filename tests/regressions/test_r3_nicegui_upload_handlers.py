"""R3 P0 regression tests for NiceGUI 3.x ``UploadEventArguments`` handling across all 3 ``ui.upload`` handlers."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("nicegui")

from nicegui.elements.upload_files import SmallFileUpload
from nicegui.events import UploadEventArguments

from aletheia_nexus.workbench.web.components.action_guard import (
    read_upload_event,
    sanitize_upload_filename,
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


def test_r3_read_upload_event_supports_nicegui3_legacy_traversal_and_size_limits() -> (
    None
):
    """read_upload_event handles NiceGUI 3.x UploadEventArguments, legacy fallback, traversal stripping, and max_bytes."""
    ev3 = _make_ng3_upload_event(
        "../../evil/dir/manifest.csv", b"\xef\xbb\xbfdoi\n10.1000/a\n", "text/csv"
    )
    fname, payload = asyncio.run(
        read_upload_event(ev3, default_name="fallback.txt", max_bytes=1024)
    )
    assert fname == "manifest.csv"
    assert payload.decode("utf-8-sig") == "doi\n10.1000/a\n"

    # Windows backslash traversal & empty/dot filenames fall back safely
    assert (
        sanitize_upload_filename(r"C:\Windows\System32\paper.pdf", default="doc.pdf")
        == "paper.pdf"
    )
    assert sanitize_upload_filename("..", default="doc.pdf") == "doc.pdf"
    assert sanitize_upload_filename("", default="doc.pdf") == "doc.pdf"

    # Oversized upload rejected via declared size BEFORE reading full payload
    ev_big = _make_ng3_upload_event("huge.pdf", b"0" * 2048, "application/pdf")
    with pytest.raises(ValueError, match="超出大小限制"):
        asyncio.run(read_upload_event(ev_big, default_name="doc.pdf", max_bytes=1024))

    # Legacy 2.x mock compatibility
    legacy = SimpleNamespace(name="../legacy.txt", content=io.BytesIO(b"10.1000/b\n"))
    legacy.content.seek(4)
    lname, lbytes = asyncio.run(read_upload_event(legacy, default_name="fallback.txt"))
    assert lname == "legacy.txt"
    assert lbytes == b"10.1000/b\n"

    # Unsupported event type fails explicitly
    with pytest.raises(TypeError):
        asyncio.run(read_upload_event(SimpleNamespace(foo="bar")))


def test_r3_all_three_page_upload_handlers_use_nicegui3_upload_event_api(
    tmp_path: Path,
) -> None:
    """Verify acquire manifest upload, acquire local PDF upload, and library attachment upload all accept real NiceGUI 3.x events."""
    from nicegui import Client, ui

    from aletheia_nexus.workbench.web.pages.acquire import render_acquire_page
    from aletheia_nexus.workbench.web.pages.library import render_library_page

    # Guard against accidental reintroduction of legacy e.content / e.name in upload handlers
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

        # 1) Invoke manifest upload with real NiceGUI 3.19 UploadEventArguments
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

        # 2) Invoke local PDF upload with real NiceGUI 3.19 UploadEventArguments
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

        # 3) Render /library with ?paper=<id>, fire initial refresh timer, click "编辑详情 / 传 SI",
        #    and invoke attachment ui.upload with real NiceGUI 3.19 UploadEventArguments
        async def _exercise_library_upload() -> None:
            paper_id = app_ctx.raw_context.library.scan()["items"][0]["id"]
            client_lib = Client(ui.page("/_test_r3_library_uploads"))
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
                import inspect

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
