"""Six-dimension status registry keyed strictly by (dimension, code).

Prevents cross-dimension collision for shared codes (e.g. PARTIAL, COMPLETED,
FAILED, NOT_FOUND, SKIPPED, MISMATCH) and enforces distinct semantic tones
across source provenance, acquisition, supplements, parsing, human actions,
and scientific reporting.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Dimension = Literal[
    "source",
    "acquisition",
    "supplement",
    "parse",
    "human",
    "science",
]

DIMENSION_LABELS: dict[Dimension, str] = {
    "source": "正文",
    "acquisition": "获取",
    "supplement": "SI",
    "parse": "解析",
    "human": "人工",
    "science": "科学",
}


@dataclass(frozen=True)
class StatusSpec:
    code: str
    dimension: Dimension
    dimension_label: str
    label: str
    tone: str
    icon: str
    explanation: str

    @property
    def badge_text(self) -> str:
        prefix = f"{self.dimension_label} "
        if self.label.startswith(prefix) or self.label.startswith(
            f"{self.dimension_label}·"
        ):
            trimmed = self.label[len(self.dimension_label) :].lstrip(" ·")
            return f"{self.dimension_label} · {trimmed}"
        return f"{self.dimension_label} · {self.label}"


_REGISTRY: dict[tuple[Dimension, str], StatusSpec] = {}


def _reg(
    dimension: Dimension,
    code: str,
    label: str,
    tone: str,
    icon: str,
    explanation: str,
    *,
    dimension_label: str | None = None,
) -> None:
    spec = StatusSpec(
        code=code,
        dimension=dimension,
        dimension_label=dimension_label or DIMENSION_LABELS[dimension],
        label=label,
        tone=tone,
        icon=icon,
        explanation=explanation,
    )
    _REGISTRY[(dimension, code)] = spec


# --- 1. Source / Provenance / Identity dimension (tone: source / warn / danger / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    (
        "VERIFIED",
        "来源已验证",
        "source",
        "verified",
        "文件存在且 DOI/题名与来源记录核验一致，不代表科学结论已核实",
    ),
    (
        "acquisition_verified",
        "可信获取已验证",
        "source",
        "verified",
        "通过受信任获取管线完成来源核验",
    ),
    (
        "verified",
        "文件指纹一致",
        "source",
        "verified",
        "磁盘 PDF 与登记 SHA-256 指纹一致",
    ),
    (
        "local_declared",
        "本地声明身份",
        "neutral",
        "inventory_2",
        "本地导入文献的声明元数据",
    ),
    ("ORIGINAL", "仍在原路径", "neutral", "folder", "源文件保持在原磁盘路径"),
    (
        "REGISTERED",
        "本地已登记",
        "source",
        "check_circle",
        "文件已通过校验并登记到文库索引",
    ),
    ("DECLARED", "声明身份", "neutral", "badge", "由本地或外部记录声明的身份"),
    ("MATCH", "身份匹配", "source", "link", "核验目标与来源声明一致"),
    ("RESOLVED", "身份已解析", "source", "fact_check", "已匹配到唯一可信文献候选"),
    (
        "RETRIEVED_UNVERIFIED",
        "已取得但未验证",
        "warn",
        "warning",
        "已下载字节但尚未完成来源或正文身份核验",
    ),
    ("AMBIGUOUS", "需确认候选", "warn", "help", "存在多个候选文献，需人工消歧"),
    ("UNKNOWN", "未知", "neutral", "help_outline", "尚未记录此维度状态"),
    ("NO_MATCH", "无可靠匹配", "warn", "search_off", "未找到足够可靠的匹配候选"),
    ("MISMATCH", "身份不匹配", "danger", "gpp_bad", "文件哈希或元数据与声明冲突"),
    (
        "hash_mismatch",
        "文件指纹不符",
        "danger",
        "gpp_bad",
        "磁盘文件字节已变化，与记录 SHA-256 不一致",
    ),
    ("missing", "文件缺失", "danger", "broken_image", "登记路径上未找到文件"),
):
    _reg("source", _code, _label, _tone, _icon, _exp)

# --- 2. Acquisition / Task execution dimension (tone: acquisition / warn / danger / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    ("QUEUED", "待执行", "neutral", "schedule", "任务已入队，等待工作线程调度"),
    ("RUNNING", "运行中", "acquisition", "sync", "任务正在执行中"),
    ("PAUSE_REQUESTED", "等待安全暂停", "warn", "pause_circle", "将在当前安全边界暂停"),
    ("PAUSED", "已暂停", "warn", "pause_circle_outline", "任务已安全暂停，可随时恢复"),
    (
        "CANCEL_REQUESTED",
        "等待安全取消",
        "warn",
        "cancel",
        "将在安全边界停止并保留已完成阶段结果",
    ),
    ("CANCELLED", "已取消", "neutral", "block", "任务已取消，已落盘文件保持完整"),
    (
        "INTERRUPTED",
        "已中断",
        "warn",
        "warning_amber",
        "进程提前结束，可通过检查点恢复",
    ),
    (
        "COMPLETED",
        "已完成",
        "acquisition",
        "task_alt",
        "本任务执行范围已完成（不等于覆盖整篇全部潜在附件或科学正确）",
    ),
    ("COMPLETE", "已完整核验", "acquisition", "task_alt", "正文与关联证据核验完整"),
    (
        "PARTIAL",
        "部分完成",
        "warn",
        "donut_large",
        "部分文献或后处理阶段未完成，可查看明细或选择重试",
    ),
    ("FAILED", "失败", "danger", "error", "执行失败，未伪造成功结果"),
    (
        "NEEDS_REVIEW",
        "需要重新核对",
        "warn",
        "rate_review",
        "正文来源、文件字节、哈希或位置已发生变化，需要重新核对；未自动重新下载正文",
    ),
    (
        "PERSISTENCE_INCOMPLETE",
        "已交付但持久化未完成",
        "warn",
        "save_as",
        "附件与单件回执已落盘，但批次清单持久化未完成；恢复权限后可重建清单",
    ),
    ("PREPARED", "材料已准备", "acquisition", "inventory", "任务输入与材料范围已就绪"),
    ("RESTORED", "已恢复原路径", "acquisition", "restore", "文件已恢复到原位置"),
    ("MOVED", "已移动", "acquisition", "drive_file_move", "文件已按事务移动"),
    ("STAGED", "已安全暂存", "acquisition", "save_alt", "已写入临时暂存区并校验"),
    ("STAGING", "正在暂存", "acquisition", "downloading", "正在分块写入暂存区"),
    ("PROMOTING", "写入目标目录", "acquisition", "publish", "正在执行原子目录写入"),
    ("SAVED", "已保存", "acquisition", "download_done", "文件字节已核验并保存"),
    (
        "REUSED",
        "已复用",
        "acquisition",
        "recycling",
        "命中已校验文件或缓存，未重复下载",
    ),
    ("CACHED", "命中缓存", "acquisition", "cached", "复用本地已校验缓存"),
    ("DEFERRED", "等待后续调度", "neutral", "hourglass_empty", "尚未轮到执行"),
    ("PENDING", "尚未执行", "neutral", "pending", "处于等待状态"),
    (
        "ALREADY_PRESENT",
        "文库已有",
        "acquisition",
        "library_add_check",
        "文库中已存在同来源文件",
    ),
    (
        "CNKI_TITLE",
        "知网标题路线",
        "acquisition",
        "travel_explore",
        "通过知网标题检索路线确认",
    ),
    ("SKIP", "需跳过", "neutral", "skip_next", "已标记为跳过"),
    ("SKIPPED", "已跳过", "neutral", "skip_next", "按策略或人工请求跳过"),
    (
        "NOT_REQUESTED",
        "未请求获取",
        "neutral",
        "remove_circle_outline",
        "本次任务未包含该步骤",
    ),
    (
        "NOT_ATTEMPTED",
        "尚未尝试",
        "neutral",
        "hourglass_disabled",
        "未发起尝试（如达到上限或跳过）",
    ),
    ("ROLLED_BACK", "已回滚", "neutral", "undo", "文件事务已验证并回滚至原状"),
    (
        "ROLLBACK_REQUIRED",
        "需要回滚",
        "danger",
        "report_problem",
        "原子事务检测到异常，需要回滚",
    ),
    (
        "EXHAUSTED",
        "获取路线已用尽",
        "warn",
        "route",
        "受支持公开与浏览器路线均已尝试完毕",
    ),
    ("ERROR", "处理出错", "danger", "error_outline", "处理过程中发生异常"),
    ("RUNNER_ERROR", "获取执行失败", "danger", "error_outline", "下载执行器运行失败"),
    ("INVALID_DOI", "DOI 格式无效", "danger", "link_off", "DOI 语法校验未通过"),
    (
        "BROWSER_UNAVAILABLE",
        "机构浏览器不可用",
        "warn",
        "web_asset_off",
        "浏览器会话未就绪或连接失败",
    ),
    ("UNSAFE_URL", "来源地址不安全", "danger", "gpp_maybe", "URL 被 SSRF/安全门禁拦截"),
    (
        "ENTITLEMENT_REQUIRED",
        "需要机构访问权限",
        "warn",
        "lock",
        "当前网络或账户无访问权限",
    ),
    ("ACCESS_DENIED", "访问被拒绝", "danger", "block", "目标站点拒绝访问"),
    ("ACCESS_BLOCKED", "访问受限", "danger", "shield", "被目标站点安全策略阻断"),
    (
        "INVALID_PDF",
        "PDF 无效",
        "danger",
        "picture_as_pdf",
        "返回字节未通过 PDF 结构核验",
    ),
    ("TOO_LARGE", "超过大小上限", "warn", "data_usage", "文件超过允许传输上限"),
    (
        "SKIPPED_TOO_LARGE",
        "文件过大，未下载",
        "warn",
        "compress",
        "超过单文件上限，请求前已跳过",
    ),
    (
        "REDIRECT_ERROR",
        "来源跳转失败",
        "danger",
        "alt_route",
        "重定向超出限制或指向受阻目标",
    ),
    ("REQUEST_ERROR", "来源请求失败", "danger", "cloud_off", "HTTP 请求失败"),
    ("NETWORK_ERROR", "网络连接失败", "danger", "wifi_off", "网络或代理连接不可达"),
    ("RATE_LIMITED", "请求频率受限", "warn", "speed", "站点限流，等待人工或冷却"),
    ("SERVICE_ERROR", "来源服务故障", "danger", "dns", "远端服务返回 5xx 故障"),
    ("NOT_FOUND", "未找到", "warn", "search_off", "受支持路线未找到目标资源"),
    (
        "NOT_SUPPORTED",
        "当前来源未覆盖",
        "neutral",
        "do_not_disturb_on",
        "该出版社或格式不在当前支持清单内",
    ),
    (
        "BUDGET_EXHAUSTED",
        "预算已用尽",
        "warn",
        "account_balance_wallet",
        "达到费用或调用上限，已停止外发",
    ),
    ("started", "请求已发起", "acquisition", "send", "请求已开始"),
    ("completed", "已完成", "acquisition", "check", "请求已完成"),
    ("timeout", "请求超时", "warn", "timer_off", "在限定时间内未响应"),
    ("network_error", "网络失败", "danger", "wifi_off", "底层网络错误"),
    (
        "DISCOVERY_INCOMPLETE",
        "SI 发现未穷尽",
        "warn",
        "warning",
        "补充材料发现路线未完整核验，不能据此断定无 SI",
    ),
    (
        "FILE_CONFLICT",
        "文件内容冲突",
        "warn",
        "report_problem",
        "磁盘文件与登记指纹不一致，已保留原件未覆盖",
    ),
    (
        "INVALID_SI_TARGET",
        "SI 目标无效",
        "danger",
        "link_off",
        "SI 任务未提供有效的论文编号或 DOI 目标",
    ),
    (
        "SI_INCOMPLETE",
        "SI 尚未完整",
        "warn",
        "warning_amber",
        "当前磁盘证据或发现范围尚未完整核验",
    ),
    (
        "FOREIGN_PART_RETAINED",
        "保留外部临时文件",
        "neutral",
        "folder_special",
        "检测到外部或来源不明的 .part 临时文件，已保留未删除",
    ),
    (
        "UNKNOWN_TEMP_ARTIFACT",
        "未知临时文件",
        "neutral",
        "help_outline",
        "检测到来源不明的临时文件，已保留未删除",
    ),
    (
        "TEMP_CLEANUP_DEFERRED",
        "临时文件稍后清理",
        "neutral",
        "schedule",
        "临时文件当前被占用或锁定，将在后续安全边界清理",
    ),
    (
        "MAIN_EVIDENCE_MISSING",
        "正文文件或旁车缺失",
        "warn",
        "broken_image",
        "正文 PDF 或来源旁车文件已缺失，需要重新核对",
    ),
    (
        "MAIN_EVIDENCE_CORRUPT",
        "正文证据校验失败",
        "warn",
        "gpp_bad",
        "正文 PDF 或来源旁车指纹已变化，需要重新核对",
    ),
):
    _reg("acquisition", _code, _label, _tone, _icon, _exp)

# --- 3. Supplement / Inventory reconciliation dimension (tone: supplement / warn / danger / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    (
        "DOI_ONLY",
        "仅 DOI 关联",
        "supplement",
        "link",
        "独立 SI 池中按 DOI 保存，尚未关联入库正文（不伪造正文 VERIFIED）",
    ),
    (
        "MAIN_LINKED",
        "已关联正文",
        "supplement",
        "dataset_linked",
        "已核对父文身份并放入所属分类共享 SI/ 目录（仍不代表整篇论文全部潜在 SI 已穷尽）",
    ),
    (
        "COMPLETED",
        "SI 已完成",
        "supplement",
        "attachment",
        "本次检查路线下的 SI 已保存",
    ),
    (
        "COMPLETE",
        "已完整核验",
        "supplement",
        "fact_check",
        "SI 文件、来源回执、清单与文库关联均已核验完整",
    ),
    ("PARTIAL", "SI 部分完成", "warn", "donut_large", "部分补充材料未能取得或超限跳过"),
    ("FAILED", "SI 获取失败", "danger", "error_outline", "补充材料发现或获取失败"),
    (
        "NEEDS_REVIEW",
        "需要重新核对",
        "warn",
        "rate_review",
        "SI 单件回执缺失或父论文归属存在冲突，需要重新核对",
    ),
    (
        "PERSISTENCE_INCOMPLETE",
        "已交付但持久化未完成",
        "warn",
        "save_as",
        "附件与单件回执已落盘，但批次清单（.si-inventory.json）持久化未完成；恢复权限后可从恢复入口重建清单，无需重复下载",
    ),
    (
        "SI_INVENTORY_WRITE_FAILED",
        "SI 清单持久化失败",
        "warn",
        "save_as",
        "批次 SI 清单（.si-inventory.json）写入失败",
    ),
    ("RUNNING", "SI 获取中", "supplement", "sync", "正在发现或保存补充材料"),
    ("QUEUED", "SI 待调度", "neutral", "schedule", "等待执行 SI 任务"),
    ("PAUSE_REQUESTED", "等待安全暂停", "warn", "pause_circle", "将在当前安全边界暂停"),
    (
        "PAUSED",
        "SI 已暂停",
        "warn",
        "pause_circle_outline",
        "SI 获取任务已安全暂停，可随时恢复",
    ),
    (
        "CANCEL_REQUESTED",
        "等待安全取消",
        "warn",
        "cancel",
        "将在安全边界停止并保留已保存附件",
    ),
    (
        "CANCELLED",
        "SI 已取消",
        "neutral",
        "block",
        "SI 获取任务已取消，已落盘文件保持完整",
    ),
    (
        "INTERRUPTED",
        "SI 已中断",
        "warn",
        "warning_amber",
        "进程提前结束，可通过检查点核对与恢复",
    ),
    ("DEFERRED", "SI 待调度", "neutral", "hourglass_empty", "尚未开始 SI 阶段"),
    ("SKIPPED", "SI 已跳过", "neutral", "skip_next", "已跳过补充材料获取"),
    (
        "NOT_REQUESTED",
        "未请求",
        "neutral",
        "remove_circle_outline",
        "尚未请求补充材料获取",
    ),
    (
        "NOT_ATTEMPTED",
        "SI 尚未尝试",
        "neutral",
        "hourglass_disabled",
        "已请求但因上限或停止未尝试",
    ),
    (
        "SI_NOT_FOUND",
        "已查路线未见",
        "neutral",
        "find_in_page",
        "已检查适用来源路线且未发现可交付 SI（不代表整篇论文绝对不存在补充材料）",
    ),
    ("NOT_FOUND", "未发现 SI", "neutral", "find_in_page", "当前路线未发现补充材料"),
    ("SAVED", "SI 已保存", "supplement", "download_done", "补充材料字节已核验落盘"),
    ("REUSED", "SI 已复用", "supplement", "recycling", "复用已校验补充材料与来源回执"),
    (
        "SKIPPED_TOO_LARGE",
        "文件过大，未下载",
        "warn",
        "compress",
        "超过单文件上限（默认 100 MiB），已跳过",
    ),
    (
        "SUPPLEMENT_PAGE_LIMIT",
        "目录页达上限",
        "warn",
        "pageview",
        "补充材料目录页超过检查数量上限",
    ),
    (
        "SUPPLEMENT_PAGE_DEPTH_LIMIT",
        "目录深度达上限",
        "warn",
        "account_tree",
        "补充材料目录页超过最大跟进深度",
    ),
    (
        "SUPPLEMENT_PAGE_FAILED",
        "目录页读取失败",
        "danger",
        "broken_image",
        "补充材料目录页请求或解析失败",
    ),
    (
        "UNHANDLED_ATTACHMENT",
        "附件尚未取得",
        "warn",
        "attachment",
        "发现明确 SI 链接但未能取得字节",
    ),
    (
        "EXCLUDED_ATTACHMENT",
        "已排除链接",
        "neutral",
        "filter_alt_off",
        "按当前策略排除的附件链接",
    ),
    (
        "EXCLUDED",
        "已主动排除",
        "neutral",
        "filter_alt_off",
        "按本次范围（如排除审稿材料）未下载",
    ),
    (
        "EMPTY_SUPPLEMENT_PLACEHOLDER",
        "空占位节点",
        "neutral",
        "check_box_outline_blank",
        "同组实际附件已核对",
    ),
    (
        "REFERENCE_ONLY",
        "仅外部链接说明",
        "neutral",
        "open_in_new",
        "出版社附件压缩包仅含外部材料链接或说明，不含实际可交付 SI 文件",
    ),
    (
        "PEER_REVIEW_EXCLUDED",
        "已排除审稿材料",
        "neutral",
        "visibility_off",
        "审稿材料默认排除，仍保留在清单记录中",
    ),
    (
        "METADATA_UNAVAILABLE",
        "元数据不可用",
        "warn",
        "cloud_off",
        "本次元数据查询未返回",
    ),
    (
        "PMC_LOOKUP_UNAVAILABLE",
        "PMC 线索不可用",
        "warn",
        "cloud_off",
        "本次 PMC 线索查询不可用",
    ),
    ("DISCOVERED", "路线已检查", "supplement", "manage_search", "来源路线检查完成"),
    (
        "NOT_CHECKED",
        "路线未检查",
        "neutral",
        "radio_button_unchecked",
        "受范围限制未查询该路线",
    ),
    (
        "NOT_SUPPORTED",
        "路线不支持",
        "neutral",
        "do_not_disturb_on",
        "该域名/出版社不在自动支持范围",
    ),
    (
        "DISCOVERY_INCOMPLETE",
        "发现未穷尽",
        "warn",
        "warning",
        "部分路线检查失败或被截断，不能据此断定无 SI",
    ),
    (
        "CHECKED",
        "路线检查通过",
        "supplement",
        "fact_check",
        "已检查全部适用来源路线（仍不构成整篇绝对完整保证）",
    ),
    ("INCOMPLETE", "清单不完整", "warn", "warning_amber", "官方清单或发现路线尚有缺项"),
    (
        "UNCONFIRMED",
        "整篇完整性未确认",
        "neutral",
        "help_outline",
        "已核对路线不构成穷尽整篇所有潜在 SI 的金标准",
    ),
    (
        "MATCHED",
        "已知清单匹配",
        "supplement",
        "checklist",
        "仅匹配该记录/版本公开声明数量，不升级为整篇绝对完整",
    ),
    (
        "MISMATCH",
        "官方清单不匹配",
        "warn",
        "rule",
        "官方声明文件数与可处理/交付候选数存在差异",
    ),
    (
        "CONFLICT",
        "元数据冲突",
        "danger",
        "report",
        "多来源清单元数据存在冲突，原始冲突保留未覆盖",
    ),
    (
        "NOT_DELIVERED",
        "候选未交付",
        "warn",
        "file_download_off",
        "已选择候选中尚无文件成功交付",
    ),
    (
        "INTERACTION_REQUIRED",
        "待人工验证",
        "human",
        "pan_tool",
        "SI 获取遇到登录或验证码，需人工完成",
    ),
    (
        "MISSING_ON_DISK",
        "磁盘文件缺失",
        "danger",
        "broken_image",
        "历史清单记录已交付的附件当前在磁盘缺失，未计为有效交付",
    ),
    (
        "TAMPERED_ON_DISK",
        "磁盘校验不符",
        "danger",
        "gpp_bad",
        "历史清单记录已交付的附件当前 SHA-256 或结构校验不符，未计为有效交付",
    ),
    (
        "FILE_CONFLICT",
        "文件内容冲突",
        "warn",
        "report_problem",
        "磁盘文件与登记指纹不一致，已保留原件未覆盖；请人工核对后再决定是否移走或重建",
    ),
    (
        "FOREIGN_PART_RETAINED",
        "保留外部临时文件",
        "neutral",
        "folder_special",
        "检测到无法证明属于本任务的外部 .part 临时文件，已安全保留未删除",
    ),
    (
        "UNKNOWN_TEMP_ARTIFACT",
        "未知临时文件",
        "neutral",
        "help_outline",
        "检测到来源不明的临时文件，已保留未删除，请人工核对",
    ),
    (
        "TEMP_CLEANUP_DEFERRED",
        "临时文件稍后清理",
        "neutral",
        "schedule",
        "临时文件当前被占用或锁定，将在后续安全边界清理",
    ),
    (
        "NO_SUCCESSFUL_CHECK",
        "无可信路线检查通过",
        "warn",
        "warning_amber",
        "适用来源均未成功完成核验，不能据此断定无补充材料",
    ),
    (
        "UNRESOLVED_LINKS",
        "存在未解析链接",
        "warn",
        "link_off",
        "发现尚未解析或未被支持的附件链接，发现范围未穷尽",
    ),
    (
        "SOURCE_ERRORS",
        "来源检查出错",
        "warn",
        "cloud_off",
        "部分补充材料来源路线发生错误，尚未完成全面核验",
    ),
    (
        "DISCOVERY_LIMIT",
        "发现达到上限",
        "warn",
        "pageview",
        "发现阶段的页面或候选数量达到上限，可能尚有未检查链接",
    ),
    (
        "NO_CHECKED_SOURCES",
        "无已检查来源",
        "warn",
        "search_off",
        "尚未成功检查任何补充材料来源路线",
    ),
    (
        "BROWSER_PAGE_UNAVAILABLE",
        "浏览器页面不可用",
        "warn",
        "web_asset_off",
        "浏览器页面未能正常就绪，相关补充材料来源未完成核验",
    ),
    (
        "PAGE_FAILED",
        "页面读取失败",
        "danger",
        "broken_image",
        "补充材料所在网页读取或解析失败",
    ),
    (
        "FILE_LIMIT",
        "数量达上限",
        "warn",
        "filter_9_plus",
        "受单篇最大 SI 文件数限制，尚有候选未下载；调高上限后可补齐",
    ),
    (
        "ROLE_EXCLUDED",
        "按角色排除",
        "neutral",
        "filter_alt_off",
        "按当前配置范围主动排除该角色的附件",
    ),
    (
        "EXPLICIT_PAGE_SCOPE",
        "限定页面范围",
        "neutral",
        "article",
        "按显式指定的页面范围完成核对",
    ),
    (
        "MISSING_FILE",
        "文件缺失",
        "danger",
        "broken_image",
        "已登记的 SI 附件文件在磁盘上缺失",
    ),
    (
        "CORRUPT_FILE",
        "文件损坏或已修改",
        "warn",
        "report_problem",
        "磁盘附件内容或格式与来源回执不一致",
    ),
    (
        "MISSING_RECEIPT",
        "来源回执缺失",
        "warn",
        "receipt_long",
        "缺少单件来源回执，无法自动验证附件归属",
    ),
    (
        "INVALID_RECEIPT",
        "来源回执无效",
        "warn",
        "gpp_bad",
        "单件来源回执损坏或字段校验未通过",
    ),
    (
        "TAMPERED_RECEIPT",
        "来源回执已篡改",
        "warn",
        "gpp_bad",
        "单件来源回执字段与预期不一致，请人工核对",
    ),
    (
        "WRONG_PARENT",
        "父论文归属冲突",
        "warn",
        "warning",
        "附件回执指向其他父论文，请人工核对",
    ),
    (
        "PARENT_MISMATCH",
        "父论文归属冲突",
        "warn",
        "warning",
        "附件回执中的父论文身份与当前正文不一致，请人工核对",
    ),
    (
        "RECEIPT_MISMATCH",
        "来源回执不匹配",
        "warn",
        "gpp_bad",
        "单件来源回执与登记文件指纹或角色不一致，请人工核对",
    ),
    (
        "MAIN_EVIDENCE_MISSING",
        "正文文件或旁车缺失",
        "warn",
        "broken_image",
        "正文 PDF 或来源旁车文件已缺失，需要重新核对",
    ),
    (
        "MAIN_EVIDENCE_CORRUPT",
        "正文证据校验失败",
        "warn",
        "gpp_bad",
        "正文 PDF 或来源旁车指纹已变化，需要重新核对",
    ),
    (
        "PUBLISHER_NOT_COVERED",
        "附件来源域名未覆盖",
        "warn",
        "do_not_disturb_on",
        "附件指向未在受支持覆盖清单内的外部主机，发现未穷尽",
    ),
    (
        "IDENTITY_NOT_CONFIRMED",
        "附件身份未确认",
        "warn",
        "help_outline",
        "出版社附件未能确认与当前论文身份一致，已保守阻断完成判定",
    ),
    (
        "DEGRADED",
        "磁盘证据已变化",
        "warn",
        "warning_amber",
        "已完成任务的磁盘文件、回执或清单状态已发生变化，需要核对或补齐",
    ),
    (
        "INVENTORY_MISMATCH",
        "清单与回执不一致",
        "warn",
        "rule",
        "批次 SI 清单与单件来源回执记录存在矛盾",
    ),
    (
        "LIBRARY_CONFLICT",
        "文库归属冲突",
        "warn",
        "warning",
        "附件在文库索引中存在归属或哈希冲突",
    ),
    (
        "UNSAFE_PATH",
        "路径不安全",
        "danger",
        "gpp_maybe",
        "附件路径越界或包含符号链接/联接，已拒绝自动处理",
    ),
    (
        "MISSING_INVENTORY",
        "批次清单缺失",
        "warn",
        "inventory_2",
        "缺少批次 .si-inventory.json 清单，可从恢复入口重建",
    ),
    (
        "INVALID_INVENTORY",
        "批次清单损坏",
        "warn",
        "report_problem",
        "批次 .si-inventory.json 清单格式或校验未通过",
    ),
    (
        "INCOMPLETE_INVENTORY",
        "批次清单未完整",
        "warn",
        "donut_large",
        "批次清单与实际已交付附件或完成状态不一致",
    ),
    (
        "PENDING_COMMIT",
        "存在未完成提交",
        "warn",
        "pending_actions",
        "检测到异常退出遗留的提交事务记录，可通过恢复入口安全收尾",
    ),
    (
        "UNPROVEN_COMMIT_ARTIFACT",
        "未确认提交产物",
        "warn",
        "report_problem",
        "检测到归属不明的提交事务产物，已保留原件，请人工核对",
    ),
    (
        "INVALID_SI_TARGET",
        "SI 目标无效",
        "danger",
        "link_off",
        "SI 任务未提供有效的论文编号或 DOI 目标",
    ),
    (
        "SI_INCOMPLETE",
        "SI 尚未完整",
        "warn",
        "warning_amber",
        "当前磁盘证据或发现范围尚未完整核验，需进一步核对或补齐",
    ),
    (
        "PAPER_EVIDENCE_CORRUPT",
        "论文证据损坏",
        "warn",
        "report_problem",
        "该论文的恢复记录或 SI 证据损坏，已隔离为待人工核对",
    ),
    (
        "MAIN_UNVERIFIED_LOCAL_DOCUMENT",
        "正文未经过获取核验",
        "warn",
        "policy",
        "该库内论文仅为本地声明导入，不能作为绑定正文执行自动补 SI",
    ),
    (
        "LIBRARY_UNAVAILABLE",
        "文库索引不可用",
        "warn",
        "folder_off",
        "文库索引不可读或扫描失败，无法核验 SI 归属证据",
    ),
    (
        "INCOMPLETE_DISCOVERY",
        "发现记录未完整",
        "warn",
        "warning_amber",
        "当前清单未证明已完成全部适用来源发现检查",
    ),
    (
        "MISSING_LIBRARY_BINDING",
        "缺少文库索引登记",
        "warn",
        "link_off",
        "磁盘 SI 附件与回执有效，但缺少文库索引绑定记录",
    ),
    ("INVALID_DOI", "DOI 格式无效", "danger", "link_off", "DOI 语法校验未通过"),
):
    _reg("supplement", _code, _label, _tone, _icon, _exp)

# --- 4. Parse & Title Translation dimension (tone: parse / warn / danger / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    (
        "PARSED",
        "已完成解析",
        "parse",
        "description",
        "已完成全部物理页解析与文本块提取（不代表全文内容绝对完整或科学结论准确）",
    ),
    (
        "PARSED_REVIEW",
        "已完成解析，局部内容待核对",
        "warn",
        "rate_review",
        "已完成全部物理页解析，但存在需人工核对的局部内容（如矢量图文字、表格结构或不确定字形）",
    ),
    (
        "PARTIAL",
        "部分完成",
        "warn",
        "segment",
        "部分页面或块未能完整解析或存在覆盖残缺",
    ),
    ("UNPARSED", "未解析", "neutral", "radio_button_unchecked", "尚未执行本地全文解析"),
    ("FAILED", "失败", "danger", "error_outline", "本地解析或标题翻译过程中失败"),
    ("READY", "可执行", "parse", "check_circle_outline", "解析工件完整就绪"),
    (
        "COMPLETED",
        "已完成",
        "parse",
        "task_alt",
        "本批解析或标题翻译任务已执行完毕（不代表全文内容绝对完整或科学结论准确）",
    ),
    ("RUNNING", "执行中", "parse", "sync", "正在执行本地解析或标题翻译"),
    ("QUEUED", "排队中", "neutral", "schedule", "任务已入队，等待工作线程调度"),
    ("PAUSE_REQUESTED", "等待安全暂停", "warn", "pause_circle", "将在当前安全边界暂停"),
    ("PAUSED", "已暂停", "warn", "pause_circle_outline", "任务已安全暂停，可随时恢复"),
    (
        "CANCEL_REQUESTED",
        "等待安全取消",
        "warn",
        "cancel",
        "将在安全边界停止并保留已完成结果",
    ),
    ("CANCELLED", "已取消", "neutral", "block", "任务已取消，已落盘产物保持完整"),
    (
        "INTERRUPTED",
        "已中断",
        "warn",
        "warning_amber",
        "进程提前结束，可核对已完成明细",
    ),
    ("SKIPPED", "已跳过", "neutral", "skip_next", "按策略或人工请求跳过"),
    (
        "CACHED",
        "命中缓存",
        "parse",
        "cached",
        "命中本地有效中文标题缓存，未重复调用模型",
    ),
    ("TRANSLATED", "已翻译", "parse", "translate", "中文标题已翻译并缓存"),
    (
        "PRESERVED_MANUAL",
        "保留人工译名",
        "human",
        "edit_note",
        "人工确认或填写的译名优先保留",
    ),
    (
        "CONCURRENT_MANUAL_EDIT",
        "保留并发人工译名",
        "human",
        "edit_note",
        "任务执行期间检测到新的人工编辑，已自动保留最新人工译名",
    ),
    ("unchecked", "尚未核对", "neutral", "help_outline", "状态尚未核对"),
):
    _reg("parse", _code, _label, _tone, _icon, _exp)

# --- 5. Human Interaction / Confirmation / Revision dimension (tone: human / warn / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    (
        "INTERACTION_REQUIRED",
        "等待人工验证",
        "human",
        "pan_tool",
        "需用户在固定浏览器中完成登录、机构认证或验证码",
    ),
    ("AUTH_REQUIRED", "需要登录授权", "human", "login", "站点要求登录授权"),
    (
        "BOT_CHALLENGE",
        "需人工通过验证",
        "human",
        "verified_user",
        "遇到站点人机挑战，绝不自动绕过",
    ),
    ("CAPTCHA", "需完成验证码", "human", "security", "需由用户本人操作验证码"),
    ("AUTHENTICATION", "需登录", "human", "key", "需要站点或机构登录"),
    ("SSO", "需机构统一登录", "human", "account_balance", "需通过机构单点登录"),
    ("MFA", "需多因素认证", "human", "phonelink_lock", "需要二次验证"),
    ("ENTITLEMENT", "需核对权限", "warn", "policy", "需要核对订阅或访问权限"),
    (
        "human_confirmed",
        "人工已确认",
        "human",
        "how_to_reg",
        "研究者本人明确核对并确认（仅限人工操作）",
    ),
    (
        "human_revised",
        "人工已修订",
        "human",
        "edit",
        "由研究者人工创建的不可变修订版本",
    ),
    (
        "ai_revised",
        "AI 已修订",
        "acquisition",
        "smart_toy",
        "由模型生成的派生修订版本（不自动标为人工已确认）",
    ),
    (
        "review_required",
        "待人工核对",
        "warn",
        "rate_review",
        "结果尚待研究者核对原文证据",
    ),
):
    _reg("human", _code, _label, _tone, _icon, _exp)

# --- 6. Scientific Reporting & Provenance Nature dimension (tone: science / warn / neutral) ---
for _code, _label, _tone, _icon, _exp in (
    ("reported", "原文报告", "science", "article", "原文中直接报告的实验或观测读数"),
    (
        "normalized",
        "已规范化",
        "science",
        "straighten",
        "按规则保留原值并规范化的科学读数",
    ),
    (
        "not_reported",
        "材料未报告",
        "neutral",
        "remove_circle_outline",
        "在当前提供的材料范围内未报告（不证明全论文不存在）",
    ),
    ("ambiguous", "存在歧义", "warn", "help", "原文表述存在多种解释，需人工核对"),
    ("uncertain", "不确定", "warn", "help_outline", "证据不足或读数存在不确定性"),
    ("unconfirmed", "科学未确认", "warn", "pending", "尚未能由当前材料确定支持"),
    ("conflicting", "存在冲突", "danger", "warning", "不同材料或段落间存在冲突读数"),
    (
        "inferred",
        "推断",
        "science",
        "psychology_alt",
        "基于已定位证据推导，非原文逐字读数",
    ),
    ("derived", "派生计算", "science", "calculate", "由原始测量值派生计算得到"),
    (
        "source_located",
        "来源可定位",
        "science",
        "my_location",
        "已绑定具体来源 ID 与物理页码",
    ),
    (
        "author_interpretation",
        "作者解释",
        "science",
        "record_voice_over",
        "来自论文作者的机理解释或讨论",
    ),
    (
        "ai_synthesis",
        "AI 综合判断",
        "acquisition",
        "hub",
        "由模型跨段落综合归并，非原文逐字陈述",
    ),
):
    _reg("science", _code, _label, _tone, _icon, _exp)


def status_spec(dimension: Dimension, code: str | None) -> StatusSpec:
    """Look up a status specification strictly by (dimension, code)."""
    normalized = "UNKNOWN" if code is None or code == "" else str(code)
    spec = _REGISTRY.get((dimension, normalized))
    if spec is not None:
        return spec
    return StatusSpec(
        code=normalized,
        dimension=dimension,
        dimension_label=DIMENSION_LABELS[dimension],
        label=normalized,
        tone="neutral",
        icon="help_outline",
        explanation=f"未在注册表显式定义的状态码（{dimension}:{normalized}）",
    )


def job_status_dimension(kind: str | None, status: str | None = None) -> Dimension:
    """Resolve the semantic status dimension for a workbench job or per-item row."""
    if status in {"INTERACTION_REQUIRED", "AUTH_REQUIRED"}:
        return "human"
    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind in {"parse", "translation", "translate"}:
        return "parse"
    if normalized_kind == "si_acquisition":
        return "supplement"
    return "acquisition"


def job_status_summary(job: dict[str, Any]) -> tuple[StatusSpec, str]:
    """Explain what was delivered while preserving the task's recorded state."""
    kind = job.get("kind")
    status = str(job.get("status") or "QUEUED")
    result = job.get("result")
    note = ""
    if isinstance(result, dict):
        if (
            kind == "research"
            and status == "COMPLETED"
            and result.get("status") == "PREPARED"
        ):
            status = "PREPARED"
            note = "原文材料已整理，尚未提取字段。"
        elif kind == "import" and status == "PARTIAL":
            items = result.get("items")
            if (
                isinstance(items, list)
                and items
                and all(
                    isinstance(item, dict) and item.get("status") == "FAILED"
                    for item in items
                )
            ):
                note = "本次没有文件导入成功。请查看各文件的失败原因后重新导入。"
    return status_spec(job_status_dimension(kind, status), status), note


def is_registered(dimension: Dimension, code: str) -> bool:
    return (dimension, code) in _REGISTRY


def find_dimensions_for_code(code: str) -> list[Dimension]:
    return [dim for (dim, item_code) in _REGISTRY if item_code == code]


def all_specs() -> dict[tuple[Dimension, str], StatusSpec]:
    return dict(_REGISTRY)
