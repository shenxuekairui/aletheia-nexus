"""Scholar's Reference Handbook (/guide) with sticky numbered chapter index."""

from __future__ import annotations

from aletheia_nexus.workbench.web.components.inline_help import inline_help

GUIDE_TOPICS = (
    {
        "id": "local_boundary",
        "num": "01",
        "title": "1. 本地零费用与安全边界",
        "summary": "全服务仅监听 127.0.0.1；本地 PDF 导入、全文解析、原文阅读与关键词检索完全不调用任何外部模型。",
        "bullets": (
            "LoopbackGuard 仅放行本地回环 Host 与同源请求，拒绝跨站写入与远程绑定。",
            "任何涉及外部模型收费（智能整理清单、外文标题批译、AI 研究规划、AI 内容提取）均需研究者每次明确勾选授权并受预算上限约束。",
            "未提交草稿与选材篮会保存到工作区，但重开或恢复草稿时会自动清除一切付费与运行授权。",
        ),
        "route": "/settings",
        "action": "查看设置与诊断",
    },
    {
        "id": "shared_si",
        "num": "02",
        "title": "2. 物理分类、共用基础名与共享 SI/ 目录",
        "summary": "同一分类目录下的正文共用该分类下的单一 SI/ 目录，不重复计入论文篇数，附件严禁乱搬乱放。",
        "bullets": (
            "正文位于分类根目录，对应补充材料与附件严格落在同分类共享 SI/ 子目录并保持稳定前缀。",
            "统计论文篇数时按已验证同 PDF 指纹与 DOI 归并，同文多份来源不会虚增论文计数。",
            "独立 SI 池先以 DOI_ONLY 登记（不伪造正文已验证），核验父文后再归入对应分类共享 SI/。",
        ),
        "route": "/library",
        "action": "前往文献库",
    },
    {
        "id": "acquire_verify",
        "num": "03",
        "title": "3. 文献获取、标题消歧与人工浏览器续取",
        "summary": "支持 DOI 清单/乱序文本解析、机构浏览器认证人工接管以及无正文情况下的独立 SI 获取。",
        "bullets": (
            "缺失 DOI 时支持标题候选检索，但系统绝不自动猜选第一条或编造 DOI，需研究者逐篇确认。",
            "遇到站点登录、SSO 或人机挑战时任务进入 INTERACTION_REQUIRED，绝不自动绕过；请在受控浏览器完成后点击继续检查。",
            "部分失败支持只选失败项或仅补取缺失 SI，已验证正文保留原文件名与字节。",
        ),
        "route": "/acquire",
        "action": "前往获取论文",
    },
    {
        "id": "organize_rename",
        "num": "04",
        "title": "4. 整理集合、译名保护与可回滚磁盘改名",
        "summary": "在预览阶段核对每一条目标路径、命名冲突与共用 SI 迁移动作，确认后生成原子事务。",
        "bullets": (
            "批量补全中文译名默认跳过已有译名或非英文原题，并始终保护研究者人工确认或手填的译名。",
            "表单条件变更后必须重新预览才能应用真实磁盘改名；进行中的 rename/rollback 事务不允许中途强行取消。",
            "每次文件整理均记录完整事务收据，可在任务中心按检查点核对并验证回滚。",
        ),
        "route": "/library",
        "action": "管理文献与整理",
    },
    {
        "id": "search_context",
        "num": "05",
        "title": "5. 全文本地解析、关键词检索与原文上下文直读",
        "summary": "解析文本与物理页原图后，在检索结果右栏即可连续阅读前后多段上下文与原页高清图。",
        "bullets": (
            "覆盖率不代表科学信息准确率；解析版本切换只作用于新建计划，历史成果保留不可变快照。",
            "同一 PDF 在多处目录有登记时，提交解析/研究前需人工消歧选择唯一来源记录。",
            "支持导出 MD/JSON 证据包，或直接将命中范围加入选材篮发起研究。",
        ),
        "route": "/search",
        "action": "前往科研检索",
    },
    {
        "id": "research_plan",
        "num": "06",
        "title": "6. 选材篮锁定、研究策略与双阶段规划",
        "summary": "先确认选材范围。本地执行只整理原文材料，可在任务中心下载。需要提取字段时，请选择模型分析并确认授权。",
        "bullets": (
            "新建普通任务默认采用 source_first（先读后组装）策略；历史缺少策略字段的任务严格保留 direct 不被静默修改。",
            "启用额外补充页推理（max_supplement_rounds > 0）时，必须额外确认 extra_pages_consent 授权。",
            "任何草稿恢复或材料范围变更都会重置授权开关，防止意外发起未核准开销。",
        ),
        "route": "/research",
        "action": "前往研究任务",
    },
    {
        "id": "results_split",
        "num": "07",
        "title": "7. 分屏核对、原文溯源与不可变版本修订",
        "summary": "左屏查看结构化字段与主张，点击任意引用即在右屏定格对应正文/SI 物理页原图与原文上下文。",
        "bullets": (
            "原始第 1 版研究结果永久保留；所有人工修订与 AI 修订都会生成带原因、作者、时间戳的子版本。",
            "诊断条目（issue）与 AI 辅助修订严禁标记为“人工已确认（human_confirmed）”。",
            "材料不足请求（requests）可直接定位页码或据此衍生新的研究任务补充材料。",
        ),
        "route": "/results",
        "action": "查看成果与核对",
    },
    {
        "id": "tasks_storage",
        "num": "08",
        "title": "8. 任务中心断点控制与跨盘存储迁移",
        "summary": "所有后台任务集中受控于任务中心；更换文库/索引/工作区路径前逐文件核对 SHA-256。",
        "bullets": (
            "任务阶段进度分为 正文 / SI / 翻译命名 / 解析 四段，可区分正常后处理与等待人工确认。",
            "浏览器连接异常仅基于封闭诊断码给出排查提示，不自动重连或关闭标签页。",
            "执行存储目录切换或迁移时工作台进入安全锁定态，等待重启后再继续操作。",
        ),
        "route": "/tasks",
        "action": "打开任务中心",
    },
)


def render_guide_page(app_ctx) -> None:  # noqa: ARG001
    """Render searchable Scholar's Reference Handbook with sticky chapter index."""
    from nicegui import ui

    selected_topic = {"id": GUIDE_TOPICS[0]["id"]}

    with ui.column().classes("w-full gap-4"):
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0"):
                with ui.row().classes("items-center gap-2.5"):
                    ui.label("操作指南 · 溯光工作台").classes("an-page-title")
                    ui.label("8 章核心协议").classes("an-count-pill")
            filter_input = (
                ui.input(placeholder="筛选指南关键词（SI、授权、回滚、原页）…")
                .props("outlined dense clearable")
                .classes("w-72")
            )

        with ui.element("div").classes("an-handbook-layout w-full"):
            # Left sticky satin-glass chapter index
            toc_col = ui.element("aside").classes("an-filter-tree")
            body_sheet = ui.element("div").classes("an-handbook-manuscript w-full")

        def render_topics(term: str = ""):
            needle = (term or "").strip().casefold()
            visible_topics = [
                topic
                for topic in GUIDE_TOPICS
                if not needle
                or needle
                in " ".join(
                    [topic["title"], topic["summary"], *topic["bullets"]]
                ).casefold()
            ]
            toc_col.clear()
            with toc_col:
                ui.label("章节目录").classes("an-tree-heading pt-0")
                for topic in visible_topics:
                    cls = "an-filter-item" + (
                        " is-selected" if selected_topic["id"] == topic["id"] else ""
                    )
                    with (
                        ui.element("button")
                        .props("type=button")
                        .classes(cls)
                        .on(
                            "click",
                            lambda tid=topic["id"]: (
                                selected_topic.update(id=tid),
                                render_topics(filter_input.value or ""),
                                ui.run_javascript(
                                    f"document.getElementById('guide-{tid}')?.scrollIntoView({{behavior:'smooth',block:'start'}});"
                                ),
                            ),
                        )
                    ):
                        ui.label(topic["title"]).classes("text-xs leading-snug")

            body_sheet.clear()
            with body_sheet, ui.element("div").classes("an-handbook-prose"):
                inline_help(
                    "六维语义状态阅读约定",
                    "正文（来源身份核验，不代表科学结论正确） · 获取（下载过程） · SI（独立或共享 SI/ 池） · "
                    "解析（本地文本/页覆盖率） · 人工（登录/验证码/人工确认） · 科学（原文报告/推断/冲突）。",
                )
                if not visible_topics:
                    ui.label(
                        "没有匹配的指南条目，请清空关键词查看全部 8 项指南。"
                    ).classes("an-info-banner w-full")
                    return

                for topic in visible_topics:
                    with (
                        ui.element("section")
                        .props(f"id=guide-{topic['id']}")
                        .classes("an-chapter-block w-full")
                    ):
                        with ui.row().classes(
                            "w-full items-start justify-between gap-3 flex-wrap"
                        ):
                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                ui.label(f"第 {topic['num']} 章").classes(
                                    "an-section-kicker"
                                )
                                ui.label(topic["title"]).classes(
                                    "text-[18px] font-bold an-serif text-[var(--an-text-primary)] leading-snug"
                                )
                            ui.button(
                                topic["action"],
                                icon="arrow_forward",
                                on_click=lambda r=topic["route"]: ui.navigate.to(r),
                            ).props("outline dense").classes("shrink-0")
                        ui.label(topic["summary"]).classes(
                            "text-[14px] font-medium text-[var(--an-text-primary)] leading-relaxed pt-1"
                        )
                        with ui.column().classes(
                            "gap-1.5 pl-3 pt-1 border-l-2 border-[var(--an-border-subtle)]"
                        ):
                            for bullet in topic["bullets"]:
                                ui.label(bullet).classes(
                                    "text-[12.5px] text-[var(--an-text-secondary)] leading-relaxed"
                                )

        filter_input.on_value_change(lambda e: render_topics(e.value or ""))
        render_topics("")
