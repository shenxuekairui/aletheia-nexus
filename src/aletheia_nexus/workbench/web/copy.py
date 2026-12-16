"""Centralized Chinese copy registry for the AN web workbench."""

from __future__ import annotations

BRAND_SHORT = "溯光"
BRAND_EN = "Aletheia Nexus"
BRAND_SUBTITLE = "本地科研工作台 · v0.9"

NAV_GROUPS = (
    {
        "group": None,
        "items": ({"route": "/", "label": "主页", "icon": "space_dashboard"},),
    },
    {
        "group": "资料",
        "items": (
            {"route": "/acquire", "label": "获取论文", "icon": "cloud_download"},
            {"route": "/library", "label": "文献库", "icon": "local_library"},
        ),
    },
    {
        "group": "研究",
        "items": (
            {"route": "/search", "label": "科研检索", "icon": "manage_search"},
            {"route": "/research", "label": "研究任务", "icon": "science"},
            {"route": "/results", "label": "成果与核对", "icon": "fact_check"},
        ),
    },
    {
        "group": "系统",
        "items": (
            {
                "route": "/tasks",
                "label": "任务中心",
                "icon": "pending_actions",
                "badge": True,
            },
            {"route": "/settings", "label": "设置", "icon": "settings"},
            {"route": "/guide", "label": "操作指南", "icon": "menu_book"},
        ),
    },
)

ROUTE_TITLES = {
    "/": "主页",
    "/acquire": "获取论文",
    "/library": "文献库",
    "/search": "科研检索",
    "/research": "研究任务",
    "/results": "成果与核对",
    "/tasks": "任务中心",
    "/settings": "设置",
    "/guide": "操作指南",
}

HERO_COPY = {
    "title": "溯光 · 本地科研工作台",
    "subtitle": "获取 → 整理 → 检索 → 研究 → 核对，全流程仅在本地 127.0.0.1 运行且来源可追溯",
    "example_doi": "10.1038/s41467-019-08805-x",
}

ONBOARDING_STEPS = (
    {
        "step": "01",
        "title": "获取或导入论文",
        "detail": "粘贴杂乱清单/DOI 或导入本地 PDF，分类与标签自由配置；机构验证时显式等待人工完成。",
        "route": "/acquire",
        "action": "前往获取",
    },
    {
        "step": "02",
        "title": "整理、译名与命名",
        "detail": "同分类共享单一 SI/ 目录，正文与附件共用稳定基础名；预览无冲突后再真实修改磁盘。",
        "route": "/library",
        "action": "打开文献库",
    },
    {
        "step": "03",
        "title": "解析与上下文检索",
        "detail": "本地解析文本与原页，按关键词检索并直接阅读前后多段上下文与原文高清图像。",
        "route": "/search",
        "action": "科研检索",
    },
    {
        "step": "04",
        "title": "选材与科研计划",
        "detail": "从选材篮锁定不可变材料快照，本地零费用或显式授权模型执行研究计划。",
        "route": "/research",
        "action": "创建任务",
    },
    {
        "step": "05",
        "title": "分屏核对与导出",
        "detail": "左屏看结构化结果、右屏直达物理页核对，人工修订保存新版本并可完整审计导出。",
        "route": "/results",
        "action": "查看成果",
    },
)

HOME_COPY = {
    "empty_banner": "当前文库尚无已登记文献。本地导入、分类整理、全文解析与关键词检索均无需模型密钥；涉及付费模型的请求均需逐次明确授权。",
    "snapshot_notice": "统计按已验证同 PDF 来源归并展示；共享 SI/ 目录不重复计入论文篇数。",
    "continue_title": "继续工作",
    "recent_results_title": "近期研究成果",
    "live_tasks_title": "进行中的任务",
    "no_active_tasks": "当前没有运行中或等待人工处理的任务。",
    "interaction_alert": "有任务正在等待你完成浏览器登录或验证码验证，请前往任务中心或获取页确认。",
    "empty_recent_papers": "还没有已入库文献，可先获取或导入第一篇 PDF。",
    "empty_recent_results": "尚未生成研究结果，可在科研检索或选材篮选定论文后发起研究。",
}

LIBRARY_COPY = {
    "heading": "文献库",
    "subheading": "按物理分类、研究集合、标签分组与保存筛选管理已验证文献及共享 SI/ 附件；所有批量操作仅在预览确认后执行。",
    "selection_note": "“全选当前页”仅勾选本页行；“加入全部筛选结果”会跨越分页纳入本次筛选的全部来源。",
    "empty_title": "当前筛选条件下没有匹配的文献",
    "empty_hint": "可清空筛选条件，或前往“获取论文”导入本地 PDF / 获取在线文献。",
    "tree_all": "全部文献",
    "tree_folders": "物理分类目录",
    "tree_collections": "固定研究集合",
    "tree_tag_groups": "标签分组",
    "tree_saved_filters": "已保存筛选",
}

BASKET_COPY = {
    "title": "选材篮",
    "subtitle": "跨页面保留当前选定的论文来源；进入 AI 研究前再次核对正文与 SI 范围。",
    "empty": "选材篮为空。可在文献库或科研检索中勾选论文加入。",
    "collection_placeholder": "保存为固定研究集合名称",
}

STORAGE_LOCK_MESSAGE = "数据存储位置正在切换或已保存，请等待完成后重新启动工作台。"

PLACEHOLDER_COPY = {
    "notice": "当前处于 Gate 2 骨架与双标杆页验证阶段；该业务路由将在 Gate 2 确认后的 Phase 4 完整接入。",
}


def table_limit_label(notice: dict) -> str:
    reason = notice.get("reason")
    label = {
        "max_cells_exceeded": "单元格数量超限",
        "max_bytes_exceeded": "文件大小超限（含解压后内容）",
        "max_chars_exceeded": "证据文本字符数超限，请减少工作表或拆分数据",
        "table_limit_exceeded": "表格超出处理上限",
    }.get(reason, reason or "表格无法读取")
    observed, limit = notice.get("observed"), notice.get("limit")
    if isinstance(observed, int) and isinstance(limit, int):
        prefix = "" if reason == "max_chars_exceeded" else "至少 "
        return f"{label}（{prefix}{observed:,}，上限 {limit:,}）"
    return label
