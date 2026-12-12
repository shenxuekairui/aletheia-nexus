"""Preview and attachment delivery share the same immutable file capability."""

from types import SimpleNamespace

import nicegui
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aletheia_nexus.workbench.file_delivery import FileRegistry
from aletheia_nexus.workbench.security import LoopbackGuard
from aletheia_nexus.workbench.web import build_ui


def test_file_attachment_preserves_preview_token_hash_and_origin_guards(
    tmp_path, monkeypatch
):
    import aletheia_nexus.workbench.web as web

    report = tmp_path / "report.html"
    report.write_text("<p>合成报告</p>", encoding="utf-8")
    files = FileRegistry([tmp_path])
    href = files.register(report)
    app = FastAPI()
    app.add_middleware(LoopbackGuard, port=80)
    monkeypatch.setattr(nicegui, "app", app)
    monkeypatch.setattr(nicegui.ui, "page", lambda *a, **kw: lambda handler: handler)
    monkeypatch.setattr(web, "FileRegistry", lambda roots: files)
    monkeypatch.setattr(web, "install_normalization_api", lambda *a, **kw: None)
    build_ui(
        SimpleNamespace(library=SimpleNamespace(root=tmp_path), workspace=tmp_path)
    )

    with TestClient(app, base_url="http://localhost") as client:
        preview = client.get(href)
        assert preview.status_code == 200
        assert preview.headers["content-disposition"].startswith("inline;")
        download = client.get(href + "?download=true")
        assert download.status_code == 200
        assert download.headers["content-disposition"].startswith("attachment;")
        assert download.content == preview.content == report.read_bytes()
        assert download.headers["cache-control"] == "no-store"
        assert client.get("/an-file/unknown?download=true").status_code == 404
        assert (
            client.get(
                href + "?download=true", headers={"origin": "https://example.org"}
            ).status_code
            == 403
        )
        report.write_text("changed", encoding="utf-8")
        assert client.get(href + "?download=true").status_code == 404


def test_serve_pdf_page_reuses_file_registry_cached_page_count(tmp_path, monkeypatch):
    import nicegui
    from an_testkit.pdf import write_pdf
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import aletheia_nexus.workbench.web as web
    from aletheia_nexus.workbench.file_delivery import FileRegistry
    from aletheia_nexus.workbench.security import LoopbackGuard

    pdf = tmp_path / "sample.pdf"
    write_pdf(
        pdf,
        [[(50, 730, 12, "Page 1")], [(50, 730, 12, "Page 2")]],
        title="Sample",
    )
    files = FileRegistry([tmp_path])
    href = files.register(pdf)
    token = href.rsplit("/", 1)[-1]

    app = FastAPI()
    app.add_middleware(LoopbackGuard, port=80)
    monkeypatch.setattr(nicegui, "app", app)
    monkeypatch.setattr(nicegui.ui, "page", lambda *a, **kw: lambda handler: handler)
    monkeypatch.setattr(web, "FileRegistry", lambda roots: files)
    monkeypatch.setattr(web, "install_normalization_api", lambda *a, **kw: None)
    monkeypatch.setattr(web, "render_page", lambda path, page: f"png-{page}".encode())
    build_ui(
        SimpleNamespace(library=SimpleNamespace(root=tmp_path), workspace=tmp_path)
    )

    count_calls = []
    orig_pdf_page_count = files.pdf_page_count

    def tracked_page_count(tok):
        count_calls.append(tok)
        return orig_pdf_page_count(tok)

    monkeypatch.setattr(files, "pdf_page_count", tracked_page_count)

    with TestClient(app, base_url="http://localhost") as client:
        r1 = client.get(f"/an-page/{token}/1")
        r2 = client.get(f"/an-page/{token}/2")
        assert r1.status_code == 200 and r1.content == b"png-1"
        assert r2.status_code == 200 and r2.content == b"png-2"
        assert client.get(f"/an-page/{token}/3").status_code == 404
        assert len(count_calls) == 3
        assert files.resolve_with_meta(token)["page_count"] == 2
