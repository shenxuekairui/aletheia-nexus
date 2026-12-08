"""Unified original page image, multi-paragraph context, and PDF reader."""

from __future__ import annotations

import base64
import shutil

from aletheia_nexus.workbench.labels import value_label

from .action_guard import action_guard, json_view


def render_source_reader(
    ctx,
    files,
    document: dict,
    *,
    page: int = 1,
    title: str | None = None,
    container=None,
    quote: str | None = None,
):
    """Render original PNG pages, region zoom, native context, and PDF iframe."""
    from nicegui import run, ui

    source = ctx.research.app.check_document(document, "direct")
    source.verify()
    page_count = int(source.identity["page_count"])
    if not 1 <= int(page) <= page_count:
        raise ValueError("PDF物理页码超出范围")
    file_url = files.register(source.pdf)
    token = file_url.rsplit("/", 1)[-1]
    url = f"{file_url}#page={int(page)}&view=FitH"
    image_url = f"/an-page/{token}/{int(page)}"
    reading = {"page": int(page)}

    def content():
        with ui.row().classes(
            "w-full items-start justify-between gap-2 pb-2 border-b border-[var(--an-border-hairline)]"
        ):
            with ui.column().classes("gap-0.5 min-w-0 grow"):
                ui.label(title or source.identity["title"]).classes(
                    "font-bold text-[15px] leading-snug an-serif"
                )
                locator_label = ui.label(
                    f"{value_label(source.identity['document_role'])} · P.{int(page)} / "
                    f"{page_count} · {value_label(source.identity['identity_basis'])}"
                ).classes("an-muted text-xs an-mono")
            pdf_link = ui.link("在新标签页打开 PDF", url, new_tab=True).classes(
                "text-xs shrink-0 pt-0.5"
            )
        if quote:
            ui.label(f"“{quote}”").classes("an-quote-block w-full")

        with (
            ui.tabs()
            .classes(
                "an-reader-tabs w-full border-b border-[var(--an-border-hairline)]"
            )
            .props(
                "dense inline-label active-color=primary indicator-color=primary align=left outside-arrows=false"
            ) as tabs
        ):
            image_tab = ui.tab("原页图像", icon="image")
            context_tab = ui.tab("前后段上下文", icon="menu_book")
            pdf_tab = ui.tab("完整 PDF", icon="picture_as_pdf")

        has_pdftoppm = bool(shutil.which("pdftoppm"))
        has_artifact = bool(document.get("artifact"))
        default_tab = image_tab if (has_pdftoppm or not has_artifact) else context_tab

        with ui.tab_panels(tabs, value=default_tab).classes("w-full"):
            with ui.tab_panel(image_tab).classes("p-0 pt-2"):
                if shutil.which("pdftoppm"):
                    with ui.row().classes(
                        "w-full items-center gap-2 flex-wrap px-3 py-2 rounded-lg bg-[var(--an-bg-subtle)] border border-[var(--an-border-hairline)]"
                    ):
                        page_number = (
                            ui.number(
                                "物理页码",
                                value=reading["page"],
                                min=1,
                                max=page_count,
                                step=1,
                            )
                            .props("outlined dense")
                            .classes("w-28")
                        )
                        previous_page = (
                            ui.button(
                                "上一页",
                                icon="chevron_left",
                                on_click=action_guard(
                                    lambda: turn_page(reading["page"] - 1)
                                ),
                            )
                            .props("flat dense")
                            .set_enabled(reading["page"] > 1)
                        )
                        next_page = (
                            ui.button(
                                "下一页",
                                icon="chevron_right",
                                on_click=action_guard(
                                    lambda: turn_page(reading["page"] + 1)
                                ),
                            )
                            .props("flat dense")
                            .set_enabled(reading["page"] < page_count)
                        )
                        ui.button(
                            "定位",
                            icon="my_location",
                            on_click=action_guard(lambda: turn_page(page_number.value)),
                        ).props("flat dense")
                        zoom_label = ui.label("显示比例 100%").classes(
                            "an-muted text-xs"
                        )
                        zoom = ui.slider(min=100, max=250, step=25, value=100).classes(
                            "w-36"
                        )
                    with ui.scroll_area().classes("w-full h-[64vh]"):
                        page_image = (
                            ui.image(image_url).classes("w-full").props("fit=contain")
                        )
                    image_link = ui.link(
                        "在新标签页放大原页图像", image_url, new_tab=True
                    )

                    def turn_page(number):
                        if (
                            type(number) not in (int, float)
                            or int(number) != number
                            or not 1 <= number <= page_count
                        ):
                            raise ValueError("物理页码超出文献范围")
                        target_page = int(number)
                        reading["page"] = target_page
                        page_number.set_value(target_page)
                        next_url = f"/an-page/{token}/{target_page}"
                        page_image.set_source(next_url)
                        image_link.props(f'href="{next_url}"')
                        pdf_link.props(
                            f'href="{file_url}#page={target_page}&view=FitH"'
                        )
                        pdf_frame.props(
                            f'src="{file_url}#page={target_page}&view=FitH"'
                        )
                        previous_page.set_enabled(target_page > 1)
                        next_page.set_enabled(target_page < page_count)
                        locator_label.set_text(
                            f"{value_label(source.identity['document_role'])} · 当前物理第 {target_page} 页 / "
                            f"{page_count} · 初始引用第 {int(page)} 页 · {value_label(source.identity['identity_basis'])}"
                        )
                        context_area.refresh()

                    page_number.on(
                        "keydown.enter",
                        action_guard(lambda: turn_page(page_number.value)),
                    )
                    zoom.on_value_change(
                        lambda e: (
                            page_image.style(f"width:{e.value}%;max-width:none"),
                            zoom_label.set_text(f"显示比例 {int(e.value)}%"),
                        )
                    )
                else:
                    ui.label(
                        "原页图像需要本地 Poppler 的 pdftoppm。请安装并加入系统 PATH 后重启；"
                        "当前仍可使用“前后段上下文”或“完整 PDF”核对。"
                    ).classes("an-info-banner w-full")

            with ui.tab_panel(context_tab).classes("p-0 pt-2"):

                @ui.refreshable
                def context_area():
                    if not document.get("artifact"):
                        ui.label(
                            "该文献尚未生成解析工件，请先执行本地解析后读取前后段上下文。"
                        ).classes("an-info-banner w-full")
                        return
                    pack = ctx.research.app.read_document_context(
                        document, pages=[reading["page"]], context_pages=1
                    )
                    evidence = pack.get("evidence") or {}
                    blocks = list(evidence.get("blocks") or [])
                    if not blocks:
                        blocks = [
                            blk
                            for inc in (evidence.get("included") or [])
                            for blk in (inc.get("blocks") or [])
                        ]
                    ui.label(
                        f"已加载物理第 {reading['page']} 页前后 ±1 页原生上下文，共 {len(blocks)} 个语义块（原文件未修改）。"
                    ).classes("an-muted text-xs mb-2")
                    with ui.scroll_area().classes(
                        "w-full h-[60vh] pr-2 an-scroll-soft"
                    ):
                        with ui.column().classes("w-full gap-2.5"):
                            last_page = None
                            for block in blocks:
                                blk_page = block.get("page")
                                if blk_page is not None and blk_page != last_page:
                                    ui.label(f"第 {blk_page} 页").classes(
                                        "an-context-page-divider"
                                    )
                                    last_page = blk_page
                                b_kind = (
                                    block.get("kind") or block.get("type") or "block"
                                )
                                b_text = block.get("text") or ""
                                is_match = bool(
                                    quote and quote.strip() and quote.strip() in b_text
                                )
                                cls = (
                                    "an-context-block border-l-4 border-l-[var(--an-primary)]"
                                    if is_match
                                    else "an-context-block"
                                )
                                with ui.element("div").classes(cls):
                                    ui.label(
                                        f"P.{blk_page} · {value_label(b_kind)} · {block.get('id', '')}"
                                    ).classes(
                                        "an-muted text-[11px] font-semibold an-mono"
                                    )
                                    ui.label(b_text).classes("an-context-block-text")
                    json_view(pack, label="原始上下文数据包（专家）")

                context_area()

            with ui.tab_panel(pdf_tab).classes("p-0 pt-2"):
                ui.label(
                    "若浏览器不支持内嵌 PDF，请切回原页图像或使用上方链接在新标签页打开。"
                ).classes("an-muted text-xs mb-1")
                pdf_frame = (
                    ui.element("iframe")
                    .props(f'src="{url}" title="PDF 原文阅读器"')
                    .classes("w-full h-[64vh] border-0")
                )

        with ui.expansion("局部放大与单页文字层", icon="zoom_in").classes(
            "an-advanced-panel w-full mt-2"
        ):
            with ui.column().classes("w-full gap-2 px-3 pb-3 pt-1"):
                regions = {
                    "整页": [0, 0, 1, 1],
                    "上半页": [0, 0, 1, 0.5],
                    "下半页": [0, 0.5, 1, 1],
                    "左半页": [0, 0, 0.5, 1],
                    "右半页": [0.5, 0, 1, 1],
                    "中央区域": [0.2, 0.2, 0.8, 0.8],
                }
                region_choice = (
                    ui.select(list(regions), value="整页", label="选择放大区域")
                    .props("outlined dense")
                    .classes("w-full")
                )
                region = (
                    ui.input("区域坐标（左,上,右,下 0–1）", value="0,0,1,1")
                    .props("outlined dense")
                    .classes("w-full")
                )
                region_choice.on_value_change(
                    lambda e: region.set_value(",".join(map(str, regions[e.value])))
                )
                crop_area = ui.column().classes("w-full")

                async def render_crop():
                    coords = [
                        float(p.strip()) for p in (region.value or "0,0,1,1").split(",")
                    ]
                    metadata, png = await run.io_bound(
                        ctx.research.app.read_original_page,
                        document,
                        reading["page"],
                        region=coords,
                    )
                    crop_area.clear()
                    with crop_area:
                        encoded = base64.b64encode(png).decode("ascii")
                        ui.image(f"data:image/png;base64,{encoded}").classes("w-full")
                        json_view(metadata, label="原页区域元数据")

                async def render_page_text():
                    report = await run.io_bound(
                        ctx.research.app.read_original_page_text,
                        document,
                        reading["page"],
                    )
                    crop_area.clear()
                    with crop_area:
                        ui.code(report.get("text") or "").classes(
                            "w-full max-h-80 overflow-auto"
                        )
                        json_view(report, label="单页文字层诊断")

                with ui.row().classes("gap-2"):
                    ui.button(
                        "放大选定区域", icon="crop", on_click=action_guard(render_crop)
                    ).props("outline")
                    ui.button(
                        "读取此页文字层",
                        icon="text_snippet",
                        on_click=action_guard(render_page_text),
                    ).props("outline")

    if container is not None:
        container.clear()
        with container:
            content()
        return None

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[1160px] max-w-[96vw] p-5 gap-3"),
    ):
        content()
        with ui.row().classes("w-full justify-end mt-2"):
            ui.button("关闭", on_click=dialog.close).props("flat")
    dialog.open()
    return dialog
