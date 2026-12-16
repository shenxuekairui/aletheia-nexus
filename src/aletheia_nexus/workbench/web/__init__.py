"""NiceGUI + FastAPI entrypoint for the 溯光 (Aletheia Nexus) web workbench."""

from __future__ import annotations

from aletheia_nexus import DISPLAY_NAME
from aletheia_nexus.processing.materials import render_page
from aletheia_nexus.workbench.file_delivery import FileRegistry
from aletheia_nexus.workbench.normalization_api import install_normalization_api

from .drafts import DraftStore
from .live import ClientSnapshotHub
from .router import SPA_PAGE_PATHS
from .selection import SelectionBasket
from .shell import AppContext, AppShell, render_storage_lock_page


def build_ui(context) -> None:
    """Register FastAPI endpoints first, then explicit SPA @ui.page routes."""
    from fastapi import HTTPException, Request, Response
    from fastapi.responses import FileResponse
    from nicegui import app, ui

    app.title = DISPLAY_NAME
    context.normalization_api = install_normalization_api(context, app=app)
    files = FileRegistry([context.library.root, context.workspace])

    @app.get("/an-file/{token}")
    def serve_file(token: str, download: bool = False):
        try:
            path = files.resolve(token)
        except (KeyError, ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        return FileResponse(
            path,
            filename=path.name,
            content_disposition_type="attachment" if download else "inline",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/an-page/{token}/{page}")
    def serve_pdf_page(token: str, page: int):
        try:
            meta = files.resolve_with_meta(token)
            path = meta["path"]
            page_count = files.pdf_page_count(token)
            if page < 1 or page > page_count:
                raise HTTPException(status_code=404, detail="Page not found")
            png = render_page(path, page)
            files.resolve_with_meta(token)
        except HTTPException:
            raise
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409,
                detail=getattr(exc, "code", "page_renderer_unavailable"),
            ) from exc
        except (KeyError, ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        return Response(
            png,
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def spa_entry(
        request: Request,
        task_id: str = "",
        artifact_id: str = "",  # noqa: ARG001
    ) -> None:
        if context.storage.busy or context.storage.restart_required:
            render_storage_lock_page(context)
            return

        client = ui.context.client
        leased = context.lease()
        files.roots = [leased.library.root.resolve(), context.workspace.resolve()]
        drafts = DraftStore(context.workspace, leased.library.root)
        basket = SelectionBasket(leased, drafts)
        hub = ClientSnapshotHub(leased, client)
        app_ctx = AppContext(
            raw_context=context,
            lease=leased,
            files=files,
            drafts=drafts,
            basket=basket,
            hub=hub,
        )
        AppShell(app_ctx, initial_path=request.url.path).build()

    # Resolve stringified Request annotation for FastAPI when fastapi is imported lazily.
    spa_entry.__annotations__["request"] = Request

    # Register explicit SPA routes only (no catch-all /{_:path} so 404 prefixes stay 404).
    entry = spa_entry
    for spa_path in reversed(SPA_PAGE_PATHS):
        entry = ui.page(spa_path)(entry)


__all__ = ["build_ui"]
