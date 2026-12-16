"""Read-only, ordinary-user projections of durable native task receipts."""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from aletheia_nexus.content.schema import classify_parse_warning
from aletheia_nexus.core.paper_request import normalize_doi
from aletheia_nexus.core.task_control import import_failure_code
from aletheia_nexus.services.supplement_evidence import has_verified_selection

from .acquisition_labels import (
    BROWSER_RECOVERY_REASON,
    browser_recovery_exception,
    unverified_main_reason,
)
from .labels import status_label, value_label
from .messages import error_record, user_message
from .scientific_text import scientific_filename_text

_CONNECTION_SCHEMA = "aletheia-nexus/browser-connection-diagnostic/v1"
_CONNECTION_CODES = {
    "browser_cdp_attach_timeout": "浏览器连接超时",
    "browser_cdp_attach_failed": "浏览器连接未完成",
    "browser_context_setup_failed": "浏览器安全初始化未完成",
}
_SI_INCOMPLETE = {
    "FAILED",
    "PARTIAL",
    "INTERACTION_REQUIRED",
    "AUTH_REQUIRED",
    "NOT_FOUND",
    "NOT_SUPPORTED",
    "NOT_ATTEMPTED",
    "PERSISTENCE_INCOMPLETE",
    "NEEDS_REVIEW",
}

UNRECORDED_PAGE_LABEL = "页码未单独记录（见原始说明）"
_URL_SCHEME_RE = re.compile(
    r"(?:https?|wss?|file|devtools|chrome-devtools)://", re.IGNORECASE
)
_DEVTOOLS_OR_ENDPOINT_RE = re.compile(
    r"/devtools/|\b(?:127\.0\.0\.1|localhost):\d+\b|connect_over_cdp|browser_cdp_",
    re.IGNORECASE,
)
_SECRET_PARAM_RE = re.compile(
    r"(?:[?&#\s;,]|^)(?:token|access_token|api_key|apikey|secret|password|passwd|auth|authorization|signature|sig|cookie)\s*[:=]"
    r"|Bearer\s+\S+"
    r"|\bprivate-(?:uuid|secret|token|key)\b",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_TRACEBACK_OR_PATH_RE = re.compile(
    r'Traceback\s*\(|File\s+"[^"]+"|[A-Za-z]:\\[^\s]+|/(?:Users|home|var|tmp|etc)/[^\s]+'
)
_BENIGN_PROPER_NOUNS_RE = re.compile(
    r"\b(?:DeepSeek|OpenAI|CrossRef|PubMed|ChemRxiv|BioRxiv|MedRxiv|PyMuPDF|WebSocket|JavaScript|TypeScript)\b"
)
_SDK_IDENT_RE = re.compile(
    r"\b(?:[A-Z][a-z]{2,}){2,}[A-Za-z0-9_]*\b"
    r"|\b[A-Z][a-z]{2,}(?:Error|Exception|Class|SDK|CDP|Client|Context|Session|Browser|Socket|Timeout|Placeholder|Transport|Driver)\b"
    r"|\b[A-Za-z0-9_]*(?:SDK|CDP)[A-Za-z0-9_]*\b"
)
_BROWSER_CONN_HINT_RE = re.compile(
    r"wss?://|/devtools/|\bcdp\b|connect_over_cdp|browser_cdp_|浏览器连接",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CODE_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,79}$")
_GENERIC_ERROR_ADVICE = "处理过程中出现异常，请展开下方专家原始诊断查看详情。"
_GENERIC_BROWSER_CONN_ADVICE = "浏览器连接未完成；请展开下方专家原始诊断查看详情。"

PARSE_WARNING_CATALOG: dict[str, dict[str, str]] = {
    # incomplete (8)
    "PAGE_EXTRACTION_FAILED": {
        "label": "页面提取失败",
        "advice": "该页底层解析出错，请核对原 PDF 页面是否损坏或加密，或查看专家诊断后重试。",
    },
    "PAGE_LIMIT_REACHED": {
        "label": "达到解析页数上限",
        "advice": "仅解析了前若干页，如需完整覆盖请调高“最多解析页数”后重新解析。",
    },
    "BLOCK_LIMIT_REACHED": {
        "label": "达到文本块数量上限",
        "advice": "文本块超过安全上限而提前截断，请核对文档结构或调整“最多文本块数”。",
    },
    "TEXT_LIMIT_REACHED": {
        "label": "达到文本字符上限",
        "advice": "提取字符数达到上限并提前停止，请按需调高“最多解析文本字符数”。",
    },
    "PAGE_WITHOUT_TEXT": {
        "label": "无可提取文本页",
        "advice": "该页可能为纯图像或扫描页，建议开启本地 OCR 重新解析或直接核对原页图像。",
    },
    "SPARSE_TEXT": {
        "label": "页面有效文本稀疏",
        "advice": "提取到的原生文本极少，建议开启本地 OCR 补全或对照原页核查。",
    },
    "IMAGE_DOMINANT_PAGE": {
        "label": "图像主导页",
        "advice": "页面主体由图像构成，原生文本可能未覆盖图内文字，建议开启 OCR 或核对原图。",
    },
    "OCR_BACKEND_FAILED": {
        "label": "OCR 后端执行失败",
        "advice": "本地 OCR 引擎运行失败，请检查 Tesseract/Poppler 环境与超时设置后重试。",
    },
    # scoped (2)
    "OCR_RECOMMENDED": {
        "label": "建议启用 OCR 复核",
        "advice": "检测到图像文字或不确定区域而当前未启用 OCR；如需识别图内或扫描文字请开启本地 OCR。",
    },
    "OPTIONAL_BACKEND_FAILED": {
        "label": "可选解析/OCR 后端失败",
        "advice": "已保留原生文本，但附加 OCR/专用后端未完成；请检查本地依赖与超时配置。",
    },
    # review (20)
    "VECTOR_TEXT_UNVERIFIED": {
        "label": "矢量图文字未核验",
        "advice": "检测到矢量路径绘制的文字（常见于图表/结构式），请对照原页图像核对数值与标注。",
    },
    "VECTOR_TEXT_SCAN_LIMIT": {
        "label": "矢量文字扫描达上限",
        "advice": "页面矢量路径过于密集已安全停止扫描，请核对对应图表原页。",
    },
    "RASTER_REGION_TEXT_UNVERIFIED": {
        "label": "栅格图像/表格区域文字未核验",
        "advice": "该图像或表格插图区域内可能含有未提取条件或数值，请对照原页核对。",
    },
    "IMAGE_LABEL_UNRESOLVED": {
        "label": "图像标注未完全关联",
        "advice": "部分图内标注未能确定归属，请核对原图标签。",
    },
    "TABLE_STRUCTURE_UNRESOLVED": {
        "label": "表格结构未完全解析",
        "advice": "已保留原始文本行，但行列网格未能可靠重建，请对照原页表格核对数据。",
    },
    "TABLE_ROW_CONTEXT_MISSING": {
        "label": "表格行上下文缺失",
        "advice": "部分单元格缺少行标题上下文，请结合原表核对条件与数值对应关系。",
    },
    "TABLE_COLUMN_COLLISION": {
        "label": "表格列对齐冲突",
        "advice": "检测到多列文本水平重叠，请对照原页核查列归属。",
    },
    "TABLE_CONTINUATION_UNRESOLVED": {
        "label": "跨行/跨页续表未完全合并",
        "advice": "续表与主表的衔接未自动确认，请对照原页核对连续表格。",
    },
    "NATIVE_GLYPH_UNCERTAIN": {
        "label": "原生字形映射不确定",
        "advice": "PDF 字体编码存在缺失或歧义字符，请核对原文符号、单位或化学式。",
    },
    "NATIVE_AMBIGUOUS_GLYPH_ROW": {
        "label": "同位置存在歧义字形行",
        "advice": "同一文本行存在多候选字形映射，请对照原页核实符号与数值。",
    },
    "NATIVE_DETACHED_SYMBOL": {
        "label": "独立悬浮符号待核对",
        "advice": "检测到与主词分离的上下标或数学符号，请核对化学式或正负号。",
    },
    "NATIVE_GLYPH_CONTEXT": {
        "label": "字形上下文修订提示",
        "advice": "已按字体上下文定位疑似异常字形，请抽查原文确认。",
    },
    "NATIVE_UNIT_MAPPING_CORRECTED": {
        "label": "单位符号映射已校正",
        "advice": "系统对异常字体中的单位符号做了映射校正，建议核对关键读数单位。",
    },
    "NATIVE_DEGREE_MAPPING_CORRECTED": {
        "label": "度数/温度符号映射已校正",
        "advice": "系统对异常字体中的度数符号做了映射校正，建议核对温度与角度数值。",
    },
    "NATIVE_GLYPH_MAPPING_CORRECTED": {
        "label": "字体字形映射已校正",
        "advice": "系统校正了损坏字体的字形映射，建议抽查涉及公式或符号处。",
    },
    "NATIVE_FONT_SYMBOL_RECOVERED": {
        "label": "特殊字体符号已恢复",
        "advice": "已从符号字体恢复希腊字母或数学符号，建议对照原页核对。",
    },
    "OCR_ENGINE_DISAGREEMENT": {
        "label": "多 OCR 引擎结果存在分歧",
        "advice": "不同识别引擎对同一区域读数不一致，请对照原页图像确认准确值。",
    },
    "OCR_ORIENTATION_UNCERTAIN": {
        "label": "页面朝向判断不确定",
        "advice": "OCR 对页面旋转方向的置信度不足，请核对识别文本顺序。",
    },
    "OCR_PRIMARY_RECOVERED": {
        "label": "主文字由 OCR 恢复",
        "advice": "部分受损原生文字已由 OCR 候选恢复，建议核对关键数值与术语。",
    },
    "OCR_GLYPH_WORD_RECOVERED": {
        "label": "局部受损词由 OCR 恢复",
        "advice": "局部受损字词已由 OCR 补全，建议对照原页核对。",
    },
    # process (13)
    "NATIVE_GLYPH_BOUNDS_CORRECTED": {
        "label": "字形边界规范化",
        "advice": "纯过程几何修正，不影响正文内容完整性。",
    },
    "NATIVE_CLIPPED_TEXT_OMITTED": {
        "label": "裁剪区外不可见文本已忽略",
        "advice": "已过滤页面可见裁剪框之外的隐藏文本。",
    },
    "MARGIN_TEXT_OMITTED": {
        "label": "页眉页脚/页边噪声已过滤",
        "advice": "纯版面清理过程，正文内容保留。",
    },
    "OCR_TRIGGERED": {
        "label": "已按需触发本地 OCR",
        "advice": "系统按策略对需要复核的区域或页面启动了本地 OCR。",
    },
    "OCR_TEXT_SUPPLEMENTED": {
        "label": "已补充 OCR 文本",
        "advice": "已将本地 OCR 识别结果补充到解析文本中。",
    },
    "OCR_ORIENTATION_CORRECTED": {
        "label": "OCR 页面方向已自动校正",
        "advice": "已按检测方向旋转图像后完成识别。",
    },
    "OCR_DESKEW_APPLIED": {
        "label": "OCR 图像倾斜已自动校正",
        "advice": "已对轻微倾斜扫描页进行纠偏处理。",
    },
    "OCR_DUPLICATE_COALESCED": {
        "label": "OCR 重复行已合并",
        "advice": "已自动去重与原生文字一致的 OCR 重复行。",
    },
    "OCR_CJK_CORROBORATED": {
        "label": "中文识别已交叉校验",
        "advice": "原生文本与 OCR 中文读数已交叉印证。",
    },
    "OCR_LABEL_NATIVE_CORROBORATED": {
        "label": "图注与正文术语已校验",
        "advice": "图像标签已与正文原生词汇完成比对。",
    },
    "OCR_REGIONS_SCOPED": {
        "label": "已限定局部区域 OCR",
        "advice": "仅对局部图像/待核对区域运行 OCR，保留原生正文。",
    },
    "OCR_FIGURE_READINGS_SCOPED": {
        "label": "已限定图内读数范围",
        "advice": "仅保留图像边界内的 OCR 读数。",
    },
    "OCR_GLYPH_CHECK_SCOPED": {
        "label": "已限定不确定字形复核范围",
        "advice": "仅对存在不确定字形的局部区域进行 OCR 比对。",
    },
}


def parse_warning_info(warning: dict) -> dict:
    """Return structured Chinese explanation for one parse warning without guessing page."""
    code = str(warning.get("code") or "UNKNOWN")
    category = classify_parse_warning(warning)
    meta = PARSE_WARNING_CATALOG.get(code)
    raw_page = warning.get("page")
    page = (
        int(raw_page)
        if isinstance(raw_page, int)
        and not isinstance(raw_page, bool)
        and raw_page >= 1
        else None
    )
    page_label = f"第 {page} 页" if page is not None else UNRECORDED_PAGE_LABEL
    return {
        "code": code,
        "category": category,
        "label": meta["label"] if meta else f"未登记解析警告（{code}）",
        "advice": (
            meta["advice"]
            if meta
            else "该警告码尚未登记，系统按保守策略阻断为待核查；请查看下方专家原始诊断并对照原页核对。"
        ),
        "page": page,
        "page_label": page_label,
        "detail": str(warning.get("detail") or ""),
        "scope": warning.get("scope"),
    }


def _task_status_dimension(kind: str | None, status: str | None = None) -> str:
    """Resolve the semantic status dimension without importing workbench.web."""
    if status in {"INTERACTION_REQUIRED", "AUTH_REQUIRED"}:
        return "human"
    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind == "import" and status == "REGISTERED":
        return "source"
    if normalized_kind in {"parse", "translation", "translate"}:
        return "parse"
    if normalized_kind == "si_acquisition":
        return "supplement"
    return "acquisition"


def reused_badge_label(kind: str | None) -> str:
    normalized = str(kind or "").strip().lower()
    if normalized == "parse":
        return "复用解析工件"
    if normalized in {"translation", "translate"}:
        return "命中标题缓存"
    if normalized == "si_acquisition":
        return "复用已验证 SI"
    return "复用已验证正文"


def reused_badge_tooltip(kind: str | None) -> str:
    normalized = str(kind or "").strip().lower()
    if normalized == "parse":
        return "已复用当前解析器版本与参数下通过来源与内容核验的不可变解析工件"
    if normalized in {"translation", "translate"}:
        return "命中本地有效中文标题缓存，未重复调用外部模型"
    if normalized == "si_acquisition":
        return "已复用通过核验的补充材料文件与来源记录，未重复下载"
    return "已直接复用文库中通过来源与内容核验的正文 PDF，未重复下载"


def _is_unsafe_ordinary_text(text: str) -> bool:
    """Detect raw URLs, CDP/DevTools endpoints, tokens, paths, or SDK class leaks."""
    if not text:
        return False
    if (
        _URL_SCHEME_RE.search(text)
        or _DEVTOOLS_OR_ENDPOINT_RE.search(text)
        or _SECRET_PARAM_RE.search(text)
        or _UUID_RE.search(text)
        or _TRACEBACK_OR_PATH_RE.search(text)
    ):
        return True
    cleaned = _BENIGN_PROPER_NOUNS_RE.sub(" ", text)
    return bool(_SDK_IDENT_RE.search(cleaned))


def sanitize_ordinary_text(
    value: object,
    *,
    fallback_code: str | None = None,
    allow_empty: bool = False,
) -> str:
    """Project an arbitrary text string safely into ordinary Chinese UI output."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if not _is_unsafe_ordinary_text(text):
        if _CJK_RE.search(text):
            return text
        rec = error_record(text)
        if rec["known"] and not _is_unsafe_ordinary_text(rec["message"]):
            return rec["message"]
        if allow_empty and not fallback_code:
            return ""
        return _safe_ordinary_error_message(fallback_code)
    if fallback_code:
        mapped = _safe_ordinary_error_message(fallback_code)
        if mapped != _GENERIC_ERROR_ADVICE:
            return mapped
    if (
        _BROWSER_CONN_HINT_RE.search(text)
        or str(fallback_code or "").strip() == "BROWSER_UNAVAILABLE"
    ):
        return _GENERIC_BROWSER_CONN_ADVICE
    return _GENERIC_ERROR_ADVICE


def _safe_ordinary_error_message(
    code: str | None,
    fallback_detail: str = "",
    *,
    allow_detail: bool = False,
) -> str:
    """Map an error code to ordinary Chinese without leaking raw SDK/URL strings."""
    norm_code = str(code or "").strip()
    if norm_code in _CONNECTION_CODES:
        return f"{_CONNECTION_CODES[norm_code]}；请查看本批恢复提示或展开专家原始诊断。"
    if norm_code in PARSE_WARNING_CATALOG:
        meta = PARSE_WARNING_CATALOG[norm_code]
        return f"{meta['label']}：{meta['advice']}"
    if norm_code and _CODE_TOKEN_RE.fullmatch(norm_code):
        rec = error_record(norm_code)
        if rec["known"] and not _is_unsafe_ordinary_text(rec["message"]):
            return rec["message"]
    if (
        allow_detail
        and fallback_detail
        and not _is_unsafe_ordinary_text(fallback_detail)
    ):
        return fallback_detail
    return _GENERIC_ERROR_ADVICE


def safe_ordinary_error_entry(err: object, *, kind: str = "") -> dict:
    """Project one error record into a sanitized ordinary-UI dict."""
    norm_kind = str(kind or "").strip().lower()
    if isinstance(err, dict):
        raw_code = str(err.get("code") or err.get("error") or "").strip()
        code = raw_code if _CODE_TOKEN_RE.fullmatch(raw_code) else "ERROR"
        raw_page = err.get("page")
        page = (
            int(raw_page)
            if isinstance(raw_page, int)
            and not isinstance(raw_page, bool)
            and raw_page >= 1
            else None
        )
        raw_stage = err.get("stage")
        stage = raw_stage if raw_stage in {"main", "si"} else None
        raw_detail = str(err.get("detail") or err.get("message") or "").strip()
        if code in _CONNECTION_CODES:
            label = _CONNECTION_CODES[code]
            detail = (
                f"SI 阶段：{_CONNECTION_CODES[code]}；请查看本批恢复提示或展开专家原始诊断。"
                if stage == "si"
                else _safe_ordinary_error_message(code)
            )
        elif code in PARSE_WARNING_CATALOG:
            label = PARSE_WARNING_CATALOG[code]["label"]
            detail = PARSE_WARNING_CATALOG[code]["advice"]
        else:
            label = (
                "未返回有效中文译名"
                if code == "untranslated_title_output"
                else "文献来源不可用"
                if code == "selected_paper_unavailable"
                else "原题已变更"
                if code == "original_title_changed"
                else "译名写入被拒绝"
                if code == "translation_store_rejected"
                else status_label(code)
                if code != "ERROR" and status_label(code) != code
                else "处理异常"
            )
            detail = _safe_ordinary_error_message(
                code if code != "ERROR" else None,
                raw_detail,
                allow_detail=(norm_kind in {"translation", "translate"}),
            )
        return {
            "code": code,
            "label": label,
            "detail": detail,
            "page": page,
            "stage": stage,
        }
    text = str(err or "").strip()
    code = text if _CODE_TOKEN_RE.fullmatch(text) else "ERROR"
    return {
        "code": code,
        "label": (
            _CONNECTION_CODES[code]
            if code in _CONNECTION_CODES
            else PARSE_WARNING_CATALOG[code]["label"]
            if code in PARSE_WARNING_CATALOG
            else "处理异常"
        ),
        "detail": _safe_ordinary_error_message(code if code != "ERROR" else None),
        "page": None,
        "stage": None,
    }


def _historical_connection_note(code: str, stage: str) -> dict:
    stage_zh = "SI 阶段" if stage == "si" else "正文阶段"
    label = _CONNECTION_CODES[code]
    return {
        "code": code,
        "stage": stage,
        "label": label,
        "detail": f"历史连接提示（{stage_zh}）：执行过程中曾出现{label}，当前以最终处理状态为准；详见专家原始诊断。",
    }


def _ordinary_errors_for_item(
    item: dict,
    kind: str,
    *,
    state: str = "",
    si_status: str = "",
) -> tuple[list[dict], list[dict]]:
    """Build sanitized current errors and historical notes without masking other errors."""
    norm_kind = str(kind or "").strip().lower()
    main_diags, si_diags = _connection_diagnostics_by_stage(
        item, independent_si=(norm_kind == "si_acquisition")
    )

    main_conn_active = (
        norm_kind in {"acquisition", "acquire"} and state == "BROWSER_UNAVAILABLE"
    )
    si_conn_active = (
        norm_kind in {"acquisition", "acquire"}
        and state == "VERIFIED"
        and isinstance(si_status, str)
        and si_status in _SI_INCOMPLETE
    ) or (
        norm_kind == "si_acquisition"
        and state in (_SI_INCOMPLETE | {"BROWSER_UNAVAILABLE"})
    )

    current_errors: list[dict] = []
    historical_notes: list[dict] = []
    seen_errors: set[tuple[str, int | None, str | None, str]] = set()
    seen_active_conn: set[tuple[str, str]] = set()
    seen_hist: set[tuple[str, str]] = set()

    def _add_error(entry: dict) -> None:
        key = (entry["code"], entry.get("page"), entry.get("stage"), entry["detail"])
        if key not in seen_errors:
            seen_errors.add(key)
            current_errors.append(entry)

    def _add_historical(code: str, stage: str) -> None:
        if code in _CONNECTION_CODES and (code, stage) not in seen_hist:
            seen_hist.add((code, stage))
            historical_notes.append(_historical_connection_note(code, stage))

    if main_conn_active:
        for diag in main_diags:
            code = str(diag.get("code") or "")
            if code in _CONNECTION_CODES and (code, "main") not in seen_active_conn:
                seen_active_conn.add((code, "main"))
                _add_error(
                    safe_ordinary_error_entry(
                        {"code": code, "stage": "main"}, kind=kind
                    )
                )
    if si_conn_active:
        for diag in si_diags:
            code = str(diag.get("code") or "")
            if code in _CONNECTION_CODES and (code, "si") not in seen_active_conn:
                seen_active_conn.add((code, "si"))
                _add_error(
                    safe_ordinary_error_entry({"code": code, "stage": "si"}, kind=kind)
                )

    for diag in main_diags:
        code = str(diag.get("code") or "")
        if (
            code in _CONNECTION_CODES
            and not main_conn_active
            and (code, "main") not in seen_active_conn
        ):
            _add_historical(code, "main")
    for diag in si_diags:
        code = str(diag.get("code") or "")
        if (
            code in _CONNECTION_CODES
            and not si_conn_active
            and (code, "si") not in seen_active_conn
        ):
            _add_historical(code, "si")

    raw_candidates: list[tuple[object, str | None]] = []
    raw_errors = item.get("errors")
    if isinstance(raw_errors, list) and raw_errors:
        raw_candidates.extend((entry, None) for entry in raw_errors if entry)
    elif item.get("error"):
        payload: dict[str, object] = {"code": item["error"]}
        if norm_kind in {"translation", "translate"} and item.get("detail"):
            payload["detail"] = item["detail"]
        raw_candidates.append((payload, None))

    supplements = item.get("supplements")
    if si_conn_active and isinstance(supplements, dict):
        si_errors = supplements.get("errors")
        if isinstance(si_errors, list):
            raw_candidates.extend((entry, "si") for entry in si_errors if entry)

    for raw_entry, forced_stage in raw_candidates:
        if forced_stage and isinstance(raw_entry, dict) and "stage" not in raw_entry:
            proj_input: object = {**raw_entry, "stage": forced_stage}
        elif forced_stage and not isinstance(raw_entry, dict):
            proj_input = {"code": str(raw_entry), "stage": forced_stage}
        else:
            proj_input = raw_entry
        projected = safe_ordinary_error_entry(proj_input, kind=kind)
        code = projected["code"]
        if code in _CONNECTION_CODES:
            conn_stage = (
                projected.get("stage")
                or forced_stage
                or ("si" if norm_kind == "si_acquisition" else "main")
            )
            if (code, conn_stage) in seen_active_conn:
                continue
            if (conn_stage == "main" and not main_conn_active) or (
                conn_stage == "si" and not si_conn_active
            ):
                _add_historical(code, conn_stage)
                continue
        _add_error(projected)

    return current_errors, historical_notes


def _summarize_parse_errors(errors: list) -> str:
    """Summarize structured parse errors (e.g. PAGE_EXTRACTION_FAILED) in concise Chinese."""
    if not errors:
        return ""
    failed_pages: set[int] = set()
    unpaged_page_failures = 0
    other_labels: Counter[str] = Counter()
    for err in errors:
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("error") or "").strip()
            raw_page = err.get("page")
            if code == "PAGE_EXTRACTION_FAILED":
                if (
                    isinstance(raw_page, int)
                    and not isinstance(raw_page, bool)
                    and raw_page >= 1
                ):
                    failed_pages.add(int(raw_page))
                else:
                    unpaged_page_failures += 1
                continue
            entry = safe_ordinary_error_entry(err, kind="parse")
            other_labels[entry["label"]] += 1
        elif err:
            entry = safe_ordinary_error_entry(err, kind="parse")
            other_labels[entry["label"]] += 1
    bits: list[str] = []
    if failed_pages:
        ordered = sorted(failed_pages)
        if len(ordered) <= 3:
            bits.append("第 " + "、".join(str(p) for p in ordered) + " 页提取失败")
        else:
            bits.append(
                "第 "
                + "、".join(str(p) for p in ordered[:3])
                + f" 页等 {len(ordered)} 页提取失败"
            )
    if unpaged_page_failures:
        bits.append(f"页面提取失败 {unpaged_page_failures} 处")
    if other_labels:
        bits.append(
            "、".join(
                f"{lbl} {cnt} 处" if cnt > 1 else lbl
                for lbl, cnt in other_labels.most_common(3)
            )
        )
    return "；".join(bits)


def _parse_item_reason(item: dict, state: str, reused: bool) -> str:
    raw_quality = item.get("quality")
    quality: dict = raw_quality if isinstance(raw_quality, dict) else {}
    raw_warnings = item.get("warnings")
    warnings: list = raw_warnings if isinstance(raw_warnings, list) else []
    raw_errors = item.get("errors")
    errors: list = raw_errors if isinstance(raw_errors, list) else []
    parts: list[str] = []

    coverage = quality.get("page_coverage")
    if isinstance(coverage, dict):
        parsed_pages = coverage.get("parsed")
        total_pages = coverage.get("total")
        if isinstance(parsed_pages, int) and isinstance(total_pages, int):
            no_text_warnings = [
                w
                for w in warnings
                if isinstance(w, dict) and w.get("code") == "PAGE_WITHOUT_TEXT"
            ]
            no_text_pages = {
                w["page"]
                for w in no_text_warnings
                if isinstance(w.get("page"), int)
                and not isinstance(w.get("page"), bool)
            }
            no_text_count = (
                len(no_text_pages) if no_text_pages else len(no_text_warnings)
            )
            cov_text = f"处理 {parsed_pages}/{total_pages} 页"
            if no_text_count > 0:
                cov_text += f"（其中 {no_text_count} 页无可提取文本）"
            parts.append(cov_text)

    text_chars = quality.get("text_characters")
    if isinstance(text_chars, int) and not isinstance(text_chars, bool):
        parts.append(f"{text_chars:,} 字")

    incomplete_counts: Counter[str] = Counter()
    review_counts: Counter[str] = Counter()
    for w in warnings:
        if not isinstance(w, dict):
            continue
        info = parse_warning_info(w)
        if info["category"] == "incomplete":
            incomplete_counts[info["label"]] += 1
        elif info["category"] == "review":
            review_counts[info["label"]] += 1

    error_summary = _summarize_parse_errors(errors)
    if state == "FAILED":
        err_text = (
            error_summary
            or _reason(item.get("error") or errors)
            or str(item.get("detail") or "")
        )
        if err_text:
            parts.append(err_text)
    elif state == "PARTIAL":
        if error_summary:
            parts.append(error_summary)
        if incomplete_counts:
            top = "、".join(
                f"{lbl} {cnt} 处" for lbl, cnt in incomplete_counts.most_common(3)
            )
            parts.append(f"覆盖未完整：{top}")
        if review_counts:
            top_rev = "、".join(
                f"{lbl} {cnt} 处" for lbl, cnt in review_counts.most_common(2)
            )
            parts.append(f"局部待核对：{top_rev}")
    elif state == "PARSED":
        if quality.get("manual_review_required"):
            if review_counts:
                top_rev = "、".join(
                    f"{lbl} {cnt} 处" for lbl, cnt in review_counts.most_common(3)
                )
                parts.append(f"局部待核对：{top_rev}")
            else:
                parts.append("已完成解析，局部内容待核对")

    if reused:
        parts.append("复用解析工件")
    return (
        " · ".join(parts)
        if parts
        else (str(item.get("detail") or "") or _reason(item.get("error") or errors))
    )


def _translation_item_reason(item: dict, state: str) -> str:
    new_zh = str(item.get("new_title_zh") or "").strip()
    prev_zh = str(item.get("previous_title_zh") or "").strip()
    err = str(item.get("error") or "").strip()
    if state == "TRANSLATED":
        if prev_zh and prev_zh != new_zh:
            return f"已译为：{new_zh}（原：{prev_zh}）"
        return f"已译为：{new_zh}" if new_zh else "中文标题已翻译"
    if state == "CACHED":
        return f"命中标题缓存：{new_zh}" if new_zh else "命中本地有效标题缓存"
    if state == "PRESERVED_MANUAL":
        return f"保留人工译名：{prev_zh}" if prev_zh else "保留已有人工译名（未覆盖）"
    if state == "CONCURRENT_MANUAL_EDIT":
        return (
            f"任务排队或执行期间检测到新的人工编辑，已保留最新译名：{new_zh}"
            if new_zh
            else "任务排队或执行期间检测到新的人工编辑，已自动保留最新人工译名"
        )
    if state == "FAILED" and err == "untranslated_title_output":
        return sanitize_ordinary_text(
            item.get("detail"), allow_empty=True
        ) or user_message(err)
    if state == "FAILED" and err == "selected_paper_unavailable":
        return "选中文献已缺失或来源不可用"
    if state == "FAILED" and err == "original_title_changed":
        return "原题在翻译期间发生变化，未写入译名"
    if state == "FAILED" and err == "translation_store_rejected":
        return "译名写入未通过安全校验，已保留原译名"
    if state == "SKIPPED" and err == "concurrent_translation_edit":
        return "任务排队或执行期间译名已被其他操作更新，已跳过以保留当前译名"
    if state == "SKIPPED" and err == "chinese_original_title":
        return "原题已含中文，跳过翻译"
    if state == "SKIPPED" and err == "missing_original_title":
        return "原题缺失，跳过翻译"
    return sanitize_ordinary_text(item.get("detail"), allow_empty=True) or _reason(
        err or item.get("errors")
    )


def _valid_connection_diagnostics(values: list) -> list[dict]:
    return [
        value
        for value in values
        if isinstance(value, dict)
        and value.get("schema") == _CONNECTION_SCHEMA
        and isinstance(value.get("code"), str)
        and value.get("code") in _CONNECTION_CODES
    ]


def _connection_diagnostics_by_stage(
    item, *, independent_si: bool = False
) -> tuple[list[dict], list[dict]]:
    """Read only the known diagnostic locations, strictly split into main vs SI stages."""
    if independent_si:
        si_candidates = [item.get("browser_connection")]
        diagnostics = item.get("diagnostics")
        si_candidates.extend(diagnostics if isinstance(diagnostics, list) else [])
        for attachment in (
            item.get("items") if isinstance(item.get("items"), list) else []
        ):
            if isinstance(attachment, dict):
                att_diags = attachment.get("diagnostics")
                si_candidates.extend(att_diags if isinstance(att_diags, list) else [])
        return ([], _valid_connection_diagnostics(si_candidates))

    main_candidates = [item.get("browser_connection")]
    diagnostics = item.get("diagnostics")
    main_candidates.extend(diagnostics if isinstance(diagnostics, list) else [])

    si_candidates = []
    supplements = item.get("supplements")
    supplements = supplements if isinstance(supplements, dict) else {}
    si_diags = supplements.get("diagnostics")
    si_candidates.extend(si_diags if isinstance(si_diags, list) else [])
    attachments = supplements.get("items")
    for attachment in attachments if isinstance(attachments, list) else []:
        if isinstance(attachment, dict):
            att_diags = attachment.get("diagnostics")
            si_candidates.extend(att_diags if isinstance(att_diags, list) else [])
    return (
        _valid_connection_diagnostics(main_candidates),
        _valid_connection_diagnostics(si_candidates),
    )


def _connection_diagnostics(item):
    """Read only the known diagnostic locations, never recursive raw payloads."""
    main_diags, si_diags = _connection_diagnostics_by_stage(item)
    return main_diags + si_diags


def _connection_items(job):
    result = job.get("result")
    result = result if isinstance(result, dict) else {}
    items = result.get("items")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    # No final result yet: retain only each paper's latest native acquisition
    # event. Parse/translation records must not create more affected papers.
    independent_si = job.get("kind") == "si_acquisition"
    latest = {}
    records = job.get("records")
    for event in [
        *(records if isinstance(records, list) else []),
        job.get("current_item"),
    ]:
        if not isinstance(event, dict):
            continue
        native = event.get("native")
        nested_res = event.get("result")
        item = {
            **(nested_res if isinstance(nested_res, dict) else {}),
            **event,
            **(native if isinstance(native, dict) else {}),
        }
        request = item.get("request")
        if not isinstance(request, dict) and not independent_si:
            continue
        key = (
            item.get("id")
            or item.get("item_id")
            or (request.get("doi") if isinstance(request, dict) else None)
            or (request.get("title") if isinstance(request, dict) else None)
            or (item.get("doi") if independent_si else None)
        )
        if isinstance(key, (str, int)):
            latest[str(key)] = item
    return list(latest.values())


def _selection_notice(item: dict, *, standalone: bool) -> str:
    """Only project an explicit, verified selection with no remaining delivery failures."""
    if item.get("needs_review") or item.get("persistence_incomplete"):
        return ""
    if not standalone and (
        (item.get("main_status") or item.get("status")) != "VERIFIED"
        or item.get("si_status") != "PARTIAL"
        or item.get("si_task_status") != "COMPLETED"
    ):
        return ""
    result = item if standalone else item.get("supplements")
    if not isinstance(result, dict) or not has_verified_selection(result):
        return ""
    return sanitize_ordinary_text(result.get("coverage_notice"), allow_empty=True)


def browser_connection_summaries(job: dict) -> list[dict]:
    """Safe, grouped recovery cards; no raw messages, actions, URLs or IDs.

    Receipts can contain arbitrary legacy/native fields. Rebuild ordinary-user
    wording from a closed set of codes and typed facts rather than displaying
    the stored SDK error, endpoint, target inventory, or suggested action text.
    """
    kind = job.get("kind")
    if kind not in {"acquisition", "acquire", "si_acquisition"}:
        return []
    independent_si = kind == "si_acquisition"

    def number(value):
        try:
            return (
                value
                if type(value) in {int, float} and math.isfinite(value) and value >= 0
                else None
            )
        except OverflowError:
            return None

    def count(value):
        return value if type(value) is int and 0 <= value < 10**9 else None

    def known_boolean(value):
        return value if type(value) is bool else None

    groups: dict[tuple, dict] = {}
    for index, item in enumerate(_connection_items(job)):
        if _selection_notice(item, standalone=independent_si):
            continue
        if independent_si:
            state = item.get("status")
            si_only = state in (_SI_INCOMPLETE | {"BROWSER_UNAVAILABLE"})
            if not si_only:
                continue
        else:
            state = item.get("main_status") or item.get("status")
            si_only = (
                state == "VERIFIED"
                and isinstance(item.get("si_status"), str)
                and item["si_status"] in _SI_INCOMPLETE
            )
            if state != "BROWSER_UNAVAILABLE" and not si_only:
                continue
        # Use stage-scoped diagnostics so a main historical timeout never
        # fabricates an SI connection failure when SI failed for another reason.
        main_diags, si_diags = _connection_diagnostics_by_stage(
            item, independent_si=independent_si
        )
        active_diags = si_diags if si_only else main_diags
        for diagnostic in active_diags:
            code = diagnostic["code"]
            facts = {
                "code": code,
                "stage": "context_setup"
                if code == "browser_context_setup_failed"
                else "cdp_attach",
                "timeout_seconds": number(diagnostic.get("timeout_seconds")),
                "websocket_connected": known_boolean(
                    diagnostic.get("websocket_connected")
                ),
                "endpoint_reachable": known_boolean(
                    diagnostic.get("endpoint_reachable")
                ),
                "page_count": count(diagnostic.get("page_count")),
                "pdf_like_page_count": count(diagnostic.get("pdf_like_page_count")),
            }
            key = tuple(facts.values())
            group = groups.setdefault(key, {**facts, "main": set(), "si": set()})
            group["si" if si_only else "main"].add(index)
    summaries = []
    retry_available = job.get("status") in {
        "PARTIAL",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
        "PERSISTENCE_INCOMPLETE",
    }
    for group in groups.values():
        main, si = len(group.pop("main")), len(group.pop("si"))
        timeout = group["timeout_seconds"]
        stage = (
            "连接现有浏览器" if group["stage"] == "cdp_attach" else "连接后的安全初始化"
        )
        state_labels = {True: "已连接", False: "未连接", None: "未知"}
        endpoint_labels = {True: "可响应", False: "未确认可响应", None: "未知"}
        fact_lines = [
            f"阶段：{stage}",
            "连接期限：" + (f"{timeout:g} 秒" if timeout is not None else "未记录"),
            "本机控制端点：" + endpoint_labels[group["endpoint_reachable"]],
            "WebSocket：" + state_labels[group["websocket_connected"]],
        ]
        if group["page_count"] is not None:
            fact_lines.append(f"原有标签：{group['page_count']} 个")
        if group["pdf_like_page_count"] is not None:
            fact_lines.append(f"可能的 PDF 标签：{group['pdf_like_page_count']} 个")
        instructions = ["本页不会自动重新连接、关闭浏览器标签或重发模型请求。"]
        if group["pdf_like_page_count"]:
            instructions.append(
                "PDF 标签只是排查线索。先保存阅读进度，再自行决定是否关闭无响应的 PDF 标签后重试，无需关闭整个浏览器。"
            )
        if retry_available:
            instructions.append(
                "使用下方“重试获取失败 / 补取 SI”预览实际范围并检查命名会话；选择其他会话时需另行完成机构登录，不迁移登录资料。"
            )
            if si:
                instructions.append(
                    "独立 SI 任务不会触发正文下载；恢复前仍会核对本地已有附件与来源回执。"
                    if independent_si
                    else "正文已验证的论文可仅补取 SI；恢复前仍会核对正文与来源文件，不重新下载有效正文。"
                )
        else:
            instructions.append(
                "任务结束后再核对失败项与恢复范围。"
                if job.get("status") not in {"COMPLETED"}
                else "这是已完成任务的历史诊断，本页不会重新执行。"
            )
        summary_text = (
            f"同一连接问题影响 {si} 篇独立 SI 任务；正文未请求。"
            if independent_si
            else f"同一连接问题影响 {main + si} 篇：{main} 篇正文尚未验证成功，{si} 篇正文已验证、仅 SI 待处理。"
        )
        summaries.append(
            {
                **group,
                "heading": _CONNECTION_CODES[group["code"]],
                "affected_count": main + si,
                "main_unavailable_count": main,
                "si_only_count": si,
                "summary": summary_text,
                "observations": " · ".join(fact_lines),
                "instructions": instructions,
                "retry_available": retry_available,
            }
        )
    return summaries


def _reason(value) -> str:
    if not value:
        return ""
    if isinstance(value, list):
        return "；".join(dict.fromkeys(_reason(v) for v in value if v))
    if isinstance(value, dict):
        raw_err = (
            value.get("error") or value.get("message") or value.get("status") or value
        )
        fallback = (
            value.get("error")
            if isinstance(value.get("error"), str)
            else value.get("status")
            if isinstance(value.get("status"), str)
            else None
        )
        reason = sanitize_ordinary_text(user_message(raw_err), fallback_code=fallback)
        page = value.get("page")
        if isinstance(page, str) and (host := urlsplit(page).hostname):
            return host + "：" + reason
        return reason
    fallback = (
        value.strip()
        if isinstance(value, str) and _CODE_TOKEN_RE.fullmatch(value.strip())
        else None
    )
    return sanitize_ordinary_text(user_message(value), fallback_code=fallback)


def _is_bound_paper_ids_si_job(job: dict, item: dict | None = None) -> bool:
    if job.get("kind") != "si_acquisition":
        return False
    params = job.get("parameters")
    if isinstance(params, dict):
        raw_reqs = params.get("requests")
        raw_pids = params.get("paper_ids")
        if (
            (raw_reqs is None or (isinstance(raw_reqs, list) and not raw_reqs))
            and isinstance(raw_pids, list)
            and any(isinstance(p, str) and p.strip() for p in raw_pids)
        ):
            return True
    if isinstance(item, dict):
        if item.get("binding_mode") == "library_paper_id" or (
            isinstance(item.get("paper_id"), str) and bool(item["paper_id"].strip())
        ):
            return True
        raw_mb = item.get("main_binding")
        if (
            isinstance(raw_mb, dict)
            and raw_mb.get("binding_mode") == "library_paper_id"
        ):
            return True
    return False


def is_existing_import(item: object) -> bool:
    """The worker records a successful registration even for an existing paper."""
    if not isinstance(item, dict):
        return False
    paper = item.get("paper")
    return item.get("status") == "ALREADY_PRESENT" or (
        item.get("status") == "REGISTERED"
        and isinstance(paper, dict)
        and paper.get("import_status") == "ALREADY_PRESENT"
    )


def task_rows(job: dict) -> list[dict]:
    raw_params = job.get("parameters")
    if isinstance(raw_params, dict) and "planning_max_cost" in raw_params:
        return []
    raw_result = job.get("result")
    result = raw_result if isinstance(raw_result, dict) else {}
    items = result.get("items")
    if not isinstance(items, list) and result.get("native_runs"):
        items = [item for run in result["native_runs"] for item in run.get("items", [])]
    if job.get("kind") == "input_normalization":
        items = [
            {
                "id": item["id"],
                "request": item["request"],
                "status": "PREPARED",
                "phase": "输入已整理，尚未获取",
                "folder": item["request"].get("folder") or "默认 / 根目录",
            }
            for item in (result.get("preview") or {}).get("items", [])
            if not item.get("duplicate")
        ]
    if not isinstance(items, list) and isinstance(result.get("preview"), dict):
        items = []
        for item in result["preview"].get("items", []):
            skipped = item.get("status") != "READY"
            state = "SKIPPED" if skipped else result.get("status", job["status"])
            if job.get("kind") == "rollback" and state == "ROLLED_BACK":
                state = "RESTORED"
            location = (
                item.get("old_path")
                if skipped or state in {"ROLLED_BACK", "RESTORED"}
                else item.get("new_path")
                if state == "COMPLETED"
                else ""
            )
            items.append(
                {
                    **item,
                    "status": state,
                    "new_path": location,
                    "folder": str(Path(location).parent)
                    if location
                    else "待核对事务日志",
                    "phase": "验证回滚"
                    if job.get("kind") == "rollback"
                    else "文件整理",
                }
            )
    if not isinstance(items, list):
        # Progress is an append-only event stream. Show each item's latest state,
        # retaining the complete event history in the expert receipt.
        latest: dict[object, dict] = {}
        raw_records = job.get("records")
        for event in raw_records if isinstance(raw_records, list) else ():
            if not isinstance(event, dict):
                continue
            raw_native = event.get("native")
            native = raw_native if isinstance(raw_native, dict) else {}
            latest[event.get("item_id", len(latest))] = {**event, **native}
        items = list(latest.values())
    rows = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        receipt_item = item
        if job.get("kind") == "import":
            # Keep the source receipt for expert diagnostics. Navigation must use
            # the registered paper, even if its temporary upload is already gone.
            paper = item.get("paper")
            if item.get("status") == "REGISTERED" and isinstance(paper, dict):
                item = {
                    **item,
                    "paper_id": paper.get("id") or item.get("paper_id"),
                    "title": paper.get("title_display") or paper.get("title_original"),
                    "folder": paper.get("folder") or "文库根目录",
                    "path": paper.get("pdf_path") or item.get("path"),
                }
            elif item.get("status") == "FAILED":
                code = import_failure_code(item.get("error"), item.get("error_code"))
                if code:
                    item = {**item, "error": code}
        si_acq_item = job.get("kind") == "si_acquisition"
        bound_paper_ids_si = _is_bound_paper_ids_si_job(job, item)
        if si_acq_item:
            # In-flight records wrap the same per-paper result saved at finish.
            raw_nested_res = item.get("result")
            nested_res = raw_nested_res if isinstance(raw_nested_res, dict) else {}
            item = {**item, **nested_res}
            if not bound_paper_ids_si and _is_bound_paper_ids_si_job(job, item):
                bound_paper_ids_si = True
        raw_request = item.get("request")
        request = raw_request if isinstance(raw_request, dict) else {}
        source = item.get("source")
        identity = source if isinstance(source, dict) else {}
        raw_doc = item.get("document")
        document = raw_doc if isinstance(raw_doc, dict) else {}
        path = (
            item.get("new_path")
            or item.get("pdf")
            or document.get("pdf")
            or item.get("path")
            or ""
        )
        title = (
            item.get("title_original")
            or item.get("title")
            or request.get("title")
            or identity.get("title")
            or (Path(path).name if path else "")
            or request.get("doi")
            or (item.get("doi") if si_acq_item else None)
            or "文献 " + str(index)
        )
        state = (
            item.get("status", "UNKNOWN")
            if si_acq_item
            else item.get("main_status") or item.get("status", "UNKNOWN")
        )
        # Keep strict results in the original receipt, including rejected source routes.
        coverage_note = _selection_notice(item, standalone=si_acq_item)
        if coverage_note:
            if si_acq_item:
                state = "COMPLETED"
            else:
                item = {**item, "si_status": "COMPLETED"}
        main_conn_diags, si_conn_diags = _connection_diagnostics_by_stage(
            item, independent_si=si_acq_item
        )
        connection_reason = None
        if state == "BROWSER_UNAVAILABLE" and (
            si_conn_diags if si_acq_item else main_conn_diags
        ):
            connection_reason = "浏览器连接未完成；请查看本批恢复提示。"
        elif (
            not si_acq_item
            and state == "VERIFIED"
            and isinstance(item.get("si_status"), str)
            and item["si_status"] in _SI_INCOMPLETE
            and si_conn_diags
        ):
            connection_reason = "正文已验证；SI 浏览器连接未完成，请查看本批恢复提示。"
        raw_item_reason = sanitize_ordinary_text(
            item.get("reason"),
            fallback_code=item.get("error") or state,
            allow_empty=True,
        )
        reason = (
            connection_reason
            or raw_item_reason
            or _reason(item.get("error") or item.get("errors"))
        )
        if si_acq_item:
            raw_att_items = item.get("items")
            att_list = [
                entry
                for entry in (raw_att_items if isinstance(raw_att_items, list) else ())
                if isinstance(entry, dict)
            ]
            saved_only = (
                int(item["saved_count"])
                if type(item.get("saved_count")) is int
                else sum(entry.get("status") == "SAVED" for entry in att_list)
            )
            reused_only = (
                int(item["reused_count"])
                if type(item.get("reused_count")) is int
                else sum(entry.get("status") == "REUSED" for entry in att_list)
            )
            saved = saved_only + reused_only
            oversized = sum(
                entry.get("status") == "SKIPPED_TOO_LARGE" for entry in att_list
            )
            reference_only = sum(
                entry.get("status") == "REFERENCE_ONLY" for entry in att_list
            )
            inv_rebuilt = bool(item.get("inventory_rebuilt"))
            needs_network = bool(item.get("needs_network"))
            conflict_only = (
                int(item["conflict_count"])
                if type(item.get("conflict_count")) is int
                else sum(
                    1
                    for entry in att_list
                    if entry.get("status") == "NEEDS_REVIEW"
                    or entry.get("reason") == "FILE_CONFLICT"
                )
            )
            discovery_inc = bool(item.get("discovery_incomplete") or coverage_note)
            si_label = "关联 SI" if bound_paper_ids_si else "独立 SI"
            main_tail = "（未重下正文）" if bound_paper_ids_si else "正文未请求。"
            if state == "NEEDS_REVIEW":
                detail_msg = (
                    reason
                    or f"{si_label} 回执、提交冲突或归属证据异常，请人工核对；未修改既有附件。"
                )
                reason = f"{detail_msg} 已核验复用 {reused_only} 份；{main_tail}"
            elif state == "PERSISTENCE_INCOMPLETE":
                reason = (
                    f"已保存或复用 {saved} 份附件与单件回执，但 .si-inventory.json 持久化未完成；恢复写入权限后可从恢复入口重建清单，无需重复下载。{main_tail}"
                    + (reason or "")
                )
            elif state == "SI_NOT_FOUND":
                reason = f"已核对可访问来源，未发现 SI；{main_tail}"
            else:
                extras: list[str] = []
                if saved_only and reused_only:
                    extras.append(f"新保存 {saved_only} 份")
                    extras.append(f"已复用 {reused_only} 份")
                elif reused_only:
                    extras.append(f"已复用 {reused_only} 份")
                if conflict_only:
                    extras.append(f"{conflict_only} 份文件冲突待人工核对")
                if discovery_inc:
                    extras.append("发现范围未完整核验")
                if inv_rebuilt:
                    extras.append("已重建本地 SI 清单")
                if needs_network:
                    extras.append("仍需联网核对")
                extra_txt = ("（" + "、".join(extras) + "）") if extras else ""
                reason = f"已保存或复用 {saved} 份附件{extra_txt}；{main_tail}" + (
                    reason or ""
                )
            next_step = sanitize_ordinary_text(item.get("next_step"), allow_empty=True)
            if next_step and next_step not in reason:
                reason = f"{reason} 下一步：{next_step}"
            if coverage_note:
                reason = f"{coverage_note} {main_tail}"
                needs_network = False
            if oversized:
                reason += f" {oversized} 份文件过大，未下载；可调高单文件上限后重试。"
            if reference_only:
                reason += f" {reference_only} 项为仅外部链接说明（非实际文件）。"
            item = {
                **item,
                "phase": (
                    "库内关联 SI 核对 / 补取" if bound_paper_ids_si else "独立 SI 获取"
                ),
                "folder": item.get("si_directory")
                or (str(Path(path).parent) if bound_paper_ids_si and path else ""),
                "document_role": (
                    item.get("document_role")
                    or identity.get("document_role")
                    or ("ARTICLE" if bound_paper_ids_si else "SUPPLEMENT")
                ),
                "si_status": state,
                "inventory_rebuilt": inv_rebuilt,
                "needs_network": needs_network,
                "saved_count": saved_only,
                "reused_count": reused_only,
                "conflict_count": conflict_only,
                "discovery_incomplete": discovery_inc,
                "needs_review": bool(
                    item.get("needs_review")
                    or state == "NEEDS_REVIEW"
                    or conflict_only > 0
                ),
            }
        kind = str(job.get("kind") or "")
        recovery_scope = task_lineage(job).get("recovery_scope")
        reused = bool(
            item.get("reused")
            or (kind in {"translation", "translate"} and state == "CACHED")
        )
        if kind == "parse":
            reason = _parse_item_reason(item, state, reused)
        elif kind in {"translation", "translate"}:
            reason = _translation_item_reason(item, state)
        elif kind in {"acquisition", "acquire"} and state == "RETRIEVED_UNVERIFIED":
            # Historical receipts can name an earlier 403 or an exhausted
            # public route even though a candidate later failed identity checks.
            reason = unverified_main_reason(item.get("base_status"))
            item = {**item, "phase": "候选 PDF 身份待核对"}
        elif kind in {"acquisition", "acquire"} and browser_recovery_exception(
            state, item.get("message")
        ):
            reason = BROWSER_RECOVERY_REASON
        elif state == "NEEDS_REVIEW" and not reason:
            reason = "正文来源、文件字节、哈希或位置已发生变化，需要重新核对；未自动重新下载正文。"
        elif state == "VERIFIED":
            # Old receipts may retain failed candidate hints even after a later
            # route delivered a verified main. Keep the audit bytes unchanged,
            # while the ordinary row describes its final main/SI states.
            if reused:
                reason = (
                    f"{connection_reason} 复用已验证正文（未重复下载）。"
                    if connection_reason
                    else "复用已验证正文：正文已取得并通过来源身份核验，未重复下载。"
                )
            else:
                reason = connection_reason or "正文已取得并通过来源身份核验。"
            if coverage_note:
                reason += " " + coverage_note
            elif (
                not connection_reason
                and item.get("si_status") == "PERSISTENCE_INCOMPLETE"
            ):
                reason += " SI 阶段：附件与单件回执已保存，但 .si-inventory.json 持久化未完成；恢复写入权限后可从恢复入口重建清单，无需重复下载。"
            elif (
                not connection_reason
                and isinstance(item.get("si_status"), str)
                and item["si_status"] in _SI_INCOMPLETE
                and isinstance(item.get("supplements"), dict)
                and item["supplements"].get("errors")
            ):
                si_err_summary = _reason(item["supplements"]["errors"])
                if si_err_summary:
                    reason += f" SI 阶段：{si_err_summary}"
            postprocess = item.get("postprocess")
            if isinstance(postprocess, dict) and postprocess.get("status") in {
                "PARTIAL",
                "FAILED",
            }:
                reason += f" 后续处理：{status_label(postprocess['status'])}，请查看该阶段的独立结果。"
        quality = item.get("quality") if isinstance(item.get("quality"), dict) else None
        manual_review_required = bool(
            quality.get("manual_review_required", False) if quality else False
        )
        display_status = (
            "PARSED_REVIEW"
            if kind == "parse" and state == "PARSED" and manual_review_required
            else state
        )
        if kind == "import" and is_existing_import(item):
            display_status = "ALREADY_PRESENT"
            reason = "文库已有这份文件，未新增副本。"
        raw_warnings = item.get("warnings")
        warnings_list = (
            deepcopy(raw_warnings)
            if kind == "parse" and isinstance(raw_warnings, list)
            else []
        )
        errors_list, historical_notes = _ordinary_errors_for_item(
            item,
            kind,
            state=state,
            si_status=str(item.get("si_status") or "NOT_REQUESTED"),
        )
        if coverage_note and si_acq_item:
            # The only remaining errors concern coverage. Keep their full records
            # in expert diagnostics and show the per-paper notice here.
            historical_notes.extend(errors_list)
            errors_list = []
        raw_detail_str = str(item.get("detail") or "").strip()
        safe_detail = (
            raw_detail_str
            if kind in {"parse", "translation", "translate"}
            and raw_detail_str
            and not _is_unsafe_ordinary_text(raw_detail_str)
            else ""
        )
        raw_paper_id = item.get("paper_id")
        if not raw_paper_id and kind in {
            "parse",
            "translation",
            "translate",
            "rename",
            "rollback",
        }:
            raw_paper_id = item.get("id") or item.get("item_id")
        paper_id = str(raw_paper_id).strip() if raw_paper_id else None
        raw_si_status = item.get("si_status", "NOT_REQUESTED")
        if recovery_scope == "si_only" and raw_si_status == "NOT_REQUESTED":
            raw_si_status = "NOT_ATTEMPTED" if state == "NEEDS_REVIEW" else "FAILED"
        rows.append(
            {
                "id": str(item.get("id") or item.get("item_id") or index),
                "receipt_index": index,
                "paper_id": paper_id,
                "job_kind": kind,
                "title": scientific_filename_text(title),
                "document_role": item.get("document_role")
                or identity.get("document_role", "ARTICLE"),
                "status": state,
                "display_status": display_status,
                "status_dimension": _task_status_dimension(kind, display_status),
                "si_status": raw_si_status,
                "coverage_notice": coverage_note,
                "phase": item.get("phase") or value_label(job.get("kind")),
                "source": source
                if isinstance(source, str)
                else item.get("source_kind", ""),
                "attempts": item.get("attempts"),
                # An unsuccessful upload has no destination in the library.
                "folder": ""
                if kind == "import" and state == "FAILED"
                else item.get("folder") or (str(Path(path).parent) if path else ""),
                "reason": reason,
                "resumed": bool(item.get("resumed")),
                "reused": reused,
                "reused_label": reused_badge_label(kind) if reused else "",
                "reused_tooltip": reused_badge_tooltip(kind) if reused else "",
                "manual_review_required": manual_review_required,
                "quality": deepcopy(quality) if quality is not None else None,
                "warnings": warnings_list,
                "errors": errors_list,
                "historical_notes": historical_notes,
                "detail": safe_detail,
                **(
                    {
                        "inventory_rebuilt": bool(item.get("inventory_rebuilt")),
                        "needs_network": bool(item.get("needs_network")),
                        "saved_count": int(item.get("saved_count") or 0),
                        "reused_count": int(item.get("reused_count") or 0),
                        "conflict_count": int(item.get("conflict_count") or 0),
                        "needs_review": bool(item.get("needs_review")),
                        "discovery_incomplete": bool(item.get("discovery_incomplete")),
                    }
                    if si_acq_item
                    else {
                        "needs_review": bool(
                            item.get("needs_review")
                            or state == "NEEDS_REVIEW"
                            or raw_si_status == "NEEDS_REVIEW"
                        ),
                    }
                ),
                "raw_item": (
                    deepcopy(receipt_item)
                    if kind in {"parse", "translation", "translate", "import"}
                    else None
                ),
            }
        )
    return rows


def _norm_path_key(raw: str) -> str:
    try:
        return os.path.normcase(str(Path(raw).resolve()))
    except OSError:
        return os.path.normcase(os.path.normpath(raw))


def _safe_normalize_doi(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return normalize_doi(raw)
    except (TypeError, ValueError):
        return None


def _is_regular_existing_file(p: Path) -> bool:
    try:
        return (
            p.is_file()
            and not p.is_symlink()
            and not (hasattr(p, "is_junction") and p.is_junction())
        )
    except OSError:
        return False


def _resolve_existing_attachment_path(
    item: dict,
    paper: dict,
    *,
    library_scan_items: list[dict] | None = None,
) -> tuple[str | None, str | None]:
    raw_path = item.get("path")
    raw_hist = (
        item.get("historical_path") or item.get("original_retrieval_path") or raw_path
    )
    historical_path = str(raw_hist) if isinstance(raw_hist, str) and raw_hist else None
    att_status = item.get("status")
    if att_status not in {"SAVED", "REUSED", "NEEDS_REVIEW"}:
        return None, historical_path

    candidates: list[str] = []
    for cand in (
        item.get("resolved_path"),
        raw_path,
        item.get("original_retrieval_path"),
    ):
        if isinstance(cand, str) and cand and cand not in candidates:
            candidates.append(cand)
    paper_pdf = paper.get("pdf") or paper.get("pdf_path")
    if (
        isinstance(paper_pdf, str)
        and paper_pdf
        and isinstance(raw_path, str)
        and raw_path
    ):
        relocated = str(Path(paper_pdf).parent / "SI" / Path(raw_path).name)
        if relocated not in candidates:
            candidates.append(relocated)

    for cand in candidates:
        p = Path(cand)
        if _is_regular_existing_file(p):
            return str(p), historical_path

    if library_scan_items and att_status in {"SAVED", "REUSED"}:
        raw_pid = paper.get("paper_id")
        target_pid = (
            raw_pid.strip() if isinstance(raw_pid, str) and raw_pid.strip() else None
        )
        raw_req = paper.get("request")
        req_doi = raw_req.get("doi") if isinstance(raw_req, dict) else None
        target_doi = _safe_normalize_doi(req_doi or paper.get("doi"))

        def _row_matches_paper(lib_row: dict) -> bool:
            if target_pid is not None and isinstance(lib_row.get("id"), str):
                if lib_row["id"] != target_pid:
                    return False
            if target_doi is not None:
                row_doi = _safe_normalize_doi(lib_row.get("doi"))
                if row_doi is not None and row_doi != target_doi:
                    return False
            return True

        # 1. Priority: match normalized source_record
        raw_sr = item.get("source_record")
        if isinstance(raw_sr, str) and raw_sr.strip():
            sr_key = _norm_path_key(raw_sr)
            for lib_row in library_scan_items:
                if not isinstance(lib_row, dict) or not _row_matches_paper(lib_row):
                    continue
                for att in lib_row.get("attachments") or ():
                    if not isinstance(att, dict):
                        continue
                    att_sr = att.get("source") or att.get("source_record")
                    if (
                        isinstance(att_sr, str)
                        and att_sr
                        and _norm_path_key(att_sr) == sr_key
                    ):
                        att_path = att.get("path")
                        if isinstance(att_path, str) and att_path:
                            p = Path(att_path)
                            if _is_regular_existing_file(p):
                                return str(p), historical_path

        # 2. Fallback: match (sha256, role) scoped to the same paper when known
        item_sha = item.get("sha256")
        item_role = item.get("role") or "SUPPLEMENT"
        if isinstance(item_sha, str) and item_sha.strip():
            for lib_row in library_scan_items:
                if not isinstance(lib_row, dict) or not _row_matches_paper(lib_row):
                    continue
                for att in lib_row.get("attachments") or ():
                    if not isinstance(att, dict):
                        continue
                    if (
                        att.get("sha256") == item_sha
                        and (att.get("role") or "SUPPLEMENT") == item_role
                    ):
                        att_path = att.get("path")
                        if isinstance(att_path, str) and att_path:
                            p = Path(att_path)
                            if _is_regular_existing_file(p):
                                return str(p), historical_path

    return None, historical_path


def attachment_rows(job: dict, *, library=None) -> list[dict]:
    scan_cache: dict[str, list[dict] | None] = {"items": None}

    def _get_library_scan_items() -> list[dict]:
        if scan_cache["items"] is not None:
            return scan_cache["items"]
        loaded: list[dict] = []
        if library is not None and hasattr(library, "scan"):
            try:
                res = library.scan()
                raw_lib_items = res.get("items") if isinstance(res, dict) else None
                if isinstance(raw_lib_items, list):
                    loaded = [it for it in raw_lib_items if isinstance(it, dict)]
            except Exception:
                loaded = []
        scan_cache["items"] = loaded
        return loaded

    rows = []
    result = job.get("result")
    raw_items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(raw_items, list):
        latest: dict[object, dict] = {}
        for idx, event in enumerate(job.get("records") or []):
            if not isinstance(event, dict):
                continue
            raw_native = event.get("native")
            native: dict = raw_native if isinstance(raw_native, dict) else {}
            raw_nested_res = event.get("result")
            nested_res: dict = (
                raw_nested_res if isinstance(raw_nested_res, dict) else {}
            )
            merged = {**nested_res, **event, **native}
            key = event.get("item_id", f"__idx_{idx}")
            latest[key] = merged
        raw_items = list(latest.values())
    _inv_statuses = {
        "SAVED",
        "REUSED",
        "FAILED",
        "CANCELLED",
        "INTERACTION_REQUIRED",
        "SKIPPED_TOO_LARGE",
        "REFERENCE_ONLY",
        "SKIPPED",
        "NEEDS_REVIEW",
    }
    for paper_index, paper in enumerate(raw_items, 1):
        if not isinstance(paper, dict):
            continue
        independent_si = job.get("kind") == "si_acquisition"
        supplements = paper if independent_si else paper.get("supplements") or {}
        if not isinstance(supplements, dict):
            supplements = {}
        att_items = supplements.get("items")
        if not isinstance(att_items, list) or not att_items:
            inv = (
                supplements.get("inventory")
                if isinstance(supplements.get("inventory"), dict)
                else (
                    paper.get("inventory")
                    if isinstance(paper.get("inventory"), dict)
                    else None
                )
            )
            if isinstance(inv, dict):
                att_items = []
                raw_inv_entries = inv.get("entries")
                for entry in (
                    raw_inv_entries if isinstance(raw_inv_entries, list) else ()
                ):
                    if not isinstance(entry, dict):
                        continue
                    delivery = entry.get("delivery")
                    if not isinstance(delivery, dict):
                        continue
                    st = delivery.get("status")
                    if st not in _inv_statuses:
                        continue
                    att_items.append(
                        {
                            "status": st,
                            "role": entry.get("role", "SUPPLEMENT"),
                            "label": entry.get("label"),
                            "url": entry.get("source_url", ""),
                            "path": delivery.get("path", ""),
                            "sha256": delivery.get("sha256"),
                            "source_record": delivery.get("source_record"),
                            "size_bytes": delivery.get("size_bytes"),
                            "limit_bytes": delivery.get("limit_bytes"),
                            "error": delivery.get("error") or delivery.get("reason"),
                        }
                    )
            else:
                att_items = []
        raw_req = paper.get("request")
        req_dict = raw_req if isinstance(raw_req, dict) else {}
        raw_sup_inv = supplements.get("inventory")
        inv_doi = (
            raw_sup_inv.get("doi")
            if isinstance(raw_sup_inv, dict) and isinstance(raw_sup_inv.get("doi"), str)
            else None
        )
        title = (
            req_dict.get("title")
            or req_dict.get("doi")
            or (paper.get("title") or paper.get("doi") if independent_si else None)
            or inv_doi
            or f"文献 {paper_index}"
        )
        seen_att_keys: set[tuple[str, str, str]] = set()
        for index, item in enumerate(att_items, 1):
            if not isinstance(item, dict):
                continue
            path = item.get("path") or urlsplit(item.get("url") or "").path
            att_status = item.get("status", "UNKNOWN")
            dedup_key = (
                str(item.get("path") or ""),
                str(item.get("label") or item.get("filename") or Path(path).name),
                str(att_status),
            )
            if dedup_key in seen_att_keys:
                continue
            seen_att_keys.add(dedup_key)
            oversized = att_status == "SKIPPED_TOO_LARGE"
            size, limit = item.get("size_bytes"), item.get("limit_bytes")
            _RECEIPT_ISSUES = {
                "MISSING_RECEIPT",
                "TAMPERED_RECEIPT",
                "INVALID_RECEIPT",
                "WRONG_PARENT",
                "PARENT_MISMATCH",
                "RECEIPT_MISMATCH",
                "UNSAFE_PATH",
            }
            raw_receipt_token = str(
                item.get("receipt_issue")
                or item.get("reason")
                or item.get("evidence_issue")
                or ""
            )
            has_receipt_issue = (
                bool(item.get("receipt_issue")) or raw_receipt_token in _RECEIPT_ISSUES
            )
            is_conflict = (
                item.get("reason") == "FILE_CONFLICT"
                or item.get("file_issue") == "FILE_CONFLICT"
                or (att_status == "NEEDS_REVIEW" and not has_receipt_issue)
            )
            reason = (
                f"文件 {size:,} 字节，超过单文件上限 {limit:,} 字节；未下载。可调高上限后重试。"
                if oversized and isinstance(size, int) and isinstance(limit, int)
                else "文件超过本次单文件上限，未下载；可调高上限后重试。"
                if oversized
                else "SI 单件来源回执缺失、损坏或与当前论文不一致，请人工核对。"
                if has_receipt_issue and att_status == "NEEDS_REVIEW"
                else "本地已有同名附件且内容与来源回执不一致（文件冲突），已保留原文件未覆盖；请人工核对。"
                if is_conflict
                else "附件浏览器连接未完成；请查看本批恢复提示。"
                if _connection_diagnostics(item)
                else _reason(item.get("error") or item.get("errors"))
                or (
                    "压缩包仅包含外部材料链接说明，未取得实际 SI 文件。"
                    if att_status == "REFERENCE_ONLY"
                    else "在取消边界停止，未完成该附件下载；已保存附件保留。"
                    if att_status == "CANCELLED"
                    else ""
                )
            )
            resolved_path, historical_path = _resolve_existing_attachment_path(
                item, paper
            )
            if resolved_path is None and library is not None:
                resolved_path, historical_path = _resolve_existing_attachment_path(
                    item, paper, library_scan_items=_get_library_scan_items()
                )
            display_path = resolved_path or historical_path or ""
            att_row: dict[str, object] = {
                "id": f"{paper_index}:{index}",
                "title": title,
                "filename": item.get("label")
                or item.get("filename")
                or Path(path).name,
                "role": item.get("role", "SUPPLEMENT"),
                "status": att_status,
                "reason": reason,
                "path": display_path,
                "resolved_path": resolved_path,
                "historical_path": historical_path,
                "exists": resolved_path is not None,
            }
            if item.get("file_issue") is not None:
                att_row["file_issue"] = item.get("file_issue")
            elif is_conflict and not has_receipt_issue:
                att_row["file_issue"] = "FILE_CONFLICT"
            if item.get("receipt_issue") is not None:
                att_row["receipt_issue"] = item.get("receipt_issue")
            elif has_receipt_issue:
                att_row["receipt_issue"] = raw_receipt_token
            rows.append(att_row)
        inv_obj = (
            supplements.get("inventory")
            if isinstance(supplements.get("inventory"), dict)
            else (
                paper.get("inventory")
                if isinstance(paper.get("inventory"), dict)
                else None
            )
        )
        delivered_att_count = sum(
            1
            for a in att_items
            if isinstance(a, dict) and a.get("status") in {"SAVED", "REUSED"}
        )
        raw_inv_counts = inv_obj.get("counts") if isinstance(inv_obj, dict) else None
        inv_counts = raw_inv_counts if isinstance(raw_inv_counts, dict) else {}
        inv_delivered = inv_counts.get("unique_delivered_files")
        delivered_count = max(
            delivered_att_count,
            int(inv_delivered) if type(inv_delivered) is int else 0,
        )
        raw_si_status = str(
            (paper.get("status") if independent_si else paper.get("si_status"))
            or supplements.get("status")
            or ""
        ).strip()
        raw_inv_delivery = (
            inv_obj.get("delivery") if isinstance(inv_obj, dict) else None
        )
        inv_delivery = raw_inv_delivery if isinstance(raw_inv_delivery, dict) else {}
        persisted_false = (
            supplements.get("inventory_persisted") is False
            or inv_delivery.get("persisted") is False
            or raw_si_status == "PERSISTENCE_INCOMPLETE"
        )
        raw_inv_entries = inv_obj.get("entries") if isinstance(inv_obj, dict) else None
        file_limit_entries = (
            [
                e
                for e in (raw_inv_entries if isinstance(raw_inv_entries, list) else ())
                if isinstance(e, dict)
                and isinstance(e.get("delivery"), dict)
                and e["delivery"].get("status") == "NOT_ATTEMPTED"
                and e["delivery"].get("reason") == "FILE_LIMIT"
            ]
            if isinstance(inv_obj, dict)
            else []
        )
        coverage_note = _selection_notice(paper, standalone=independent_si)
        if (
            coverage_note
            or supplements.get("truncated")
            or supplements.get("errors")
            or persisted_false
            or file_limit_entries
            or (
                independent_si
                and (
                    paper.get("needs_network")
                    or (paper.get("inventory_rebuilt") and raw_si_status != "COMPLETED")
                )
            )
        ):
            if persisted_false:
                cov_status = "PERSISTENCE_INCOMPLETE"
                cov_reason = (
                    f"已保存 {delivered_count} 份附件与单件回执，但 .si-inventory.json 持久化未完成；"
                    "恢复写入权限后可从恢复入口重建清单，无需重复下载。"
                )
            elif coverage_note:
                cov_status = "DISCOVERY_INCOMPLETE"
                cov_reason = coverage_note
            elif (
                independent_si
                and paper.get("inventory_rebuilt")
                and paper.get("needs_network")
            ):
                cov_status = "PARTIAL"
                cov_reason = f"已基于本地可信证据恢复 {delivered_count} 份存量附件并重建本地 SI 清单；仍需联网核对完整候选清单。"
            elif delivered_count == 0 and raw_si_status in {
                "FAILED",
                "CANCELLED",
                "INTERACTION_REQUIRED",
                "AUTH_REQUIRED",
                "NEEDS_REVIEW",
            }:
                cov_status = raw_si_status
                cov_reason = _reason(supplements.get("errors")) or (
                    "任务已取消，本次未交付任何 SI 附件。"
                    if raw_si_status == "CANCELLED"
                    else "SI 证据存在冲突或缺失，请人工核对。"
                    if raw_si_status == "NEEDS_REVIEW"
                    else "SI 获取未成功，本次未交付任何附件。"
                )
            elif (
                delivered_count == 0
                and supplements.get("errors")
                and not supplements.get("truncated")
            ):
                cov_status = (
                    raw_si_status
                    if raw_si_status
                    in {
                        "FAILED",
                        "CANCELLED",
                        "INTERACTION_REQUIRED",
                        "AUTH_REQUIRED",
                        "NEEDS_REVIEW",
                    }
                    else "FAILED"
                )
                cov_reason = _reason(supplements.get("errors"))
            else:
                cov_status = "PARTIAL"
                if file_limit_entries:
                    cov_reason = (
                        f"已交付 {delivered_count} 份附件；尚有 {len(file_limit_entries)} 项候选因单篇数量上限（FILE_LIMIT）未尝试，"
                        "可调高“每篇最多获取 SI 数量”后发起恢复。"
                    )
                elif supplements.get("truncated"):
                    cov_reason = (
                        "达到附件数量限制，尚有附件未尝试；可调高上限后发起恢复。"
                    )
                else:
                    cov_reason = _reason(supplements.get("errors"))
            rows.append(
                {
                    "id": f"{paper_index}:coverage",
                    "title": title,
                    "filename": "附件覆盖范围",
                    "role": "SUPPLEMENT",
                    "status": cov_status,
                    "reason": cov_reason,
                    "path": "",
                    "resolved_path": None,
                    "historical_path": None,
                }
            )
    return rows


def task_costs(job: dict) -> list[dict]:
    result = job.get("result") or {}
    summaries = []
    label = (
        "AI 整理输入"
        if job.get("kind") == "input_normalization"
        else "标题翻译"
        if job.get("kind") == "translation"
        else "科研模型"
    )
    reports = [(label, result)]
    if isinstance(job.get("planning_calls"), list):
        reports.append(
            (
                "自然语言规划",
                {
                    "calls": job["planning_calls"],
                    "usage": job.get("planning_usage"),
                },
            )
        )
    if not isinstance(result.get("usage"), dict):
        reports.extend(("科研模型", run) for run in result.get("native_runs", []))
    if isinstance(result.get("translation"), dict):
        reports.append(("标题翻译", result["translation"]))
    for label, report in reports:
        calls = report.get("calls")
        usage = report.get("usage")
        if isinstance(calls, list):
            unknown = [c for c in calls if c.get("estimated_cost") is None]
            known = [
                c["estimated_cost"]
                for c in calls
                if c.get("estimated_cost") is not None
            ]
            model = (report.get("options") or {}).get("model") or {}
            summaries.append(
                {
                    "label": "标题翻译"
                    if report.get("options") and label == "科研模型"
                    else label,
                    "calls": len(calls),
                    "currency": (usage or {}).get("currency")
                    or model.get("currency", "CNY"),
                    "known_cost": sum(known) if known or not unknown else None,
                    "reserved_cost": sum(c.get("reserved_cost") or 0 for c in unknown),
                    "unknown_calls": len(unknown),
                }
            )
        elif isinstance(usage, dict) and usage.get("http_attempts") is not None:
            summaries.append(
                {
                    "label": label,
                    "calls": usage["http_attempts"],
                    "currency": usage.get("currency", "CNY"),
                    "known_cost": usage.get("estimated_cost"),
                    "reserved_cost": None,
                    "unknown_calls": max(
                        usage.get("unknown_cost_calls", 0),
                        usage.get("unknown_usage_calls", 0),
                    ),
                }
            )
    return summaries


def task_cost_text(cost: dict) -> str:
    """Keep cost estimates, unknown charges and reservations distinct."""
    calls = cost["calls"]
    currency = cost["currency"]
    known = cost["known_cost"]
    parts = [cost["label"], f"调用 {calls} 次"]
    if isinstance(known, (int, float)) and math.isfinite(known):
        label = "已知部分预计费用" if cost["unknown_calls"] else "预计费用"
        parts.append(f"{label} {known:g} {currency}")
    else:
        known = None
    if cost["unknown_calls"]:
        parts.append(f"其中 {cost['unknown_calls']} 次费用待核对")
    elif known is None and calls:
        parts.append("费用待核对")
    if cost["reserved_cost"]:
        parts.append(f"预留 {cost['reserved_cost']:g} {currency}")
    return " · ".join(parts)


def task_counts(rows: list[dict]) -> dict:
    success = {
        "COMPLETED",
        "VERIFIED",
        "PARSED",
        "REGISTERED",
        "REUSED",
        "CACHED",
        "TRANSLATED",
        "PRESERVED_MANUAL",
        "CONCURRENT_MANUAL_EDIT",
        "ALREADY_PRESENT",
        "PREPARED",
        "RESTORED",
    }
    failed = {
        "FAILED",
        "EXHAUSTED",
        "NOT_FOUND",
        "ACCESS_DENIED",
        "ERROR",
        "RUNNER_ERROR",
        "INVALID_DOI",
        "BROWSER_UNAVAILABLE",
        "UNSAFE_URL",
        "MISMATCH",
        "INVALID_PDF",
        "RETRIEVED_UNVERIFIED",
        "ENTITLEMENT_REQUIRED",
        "ACCESS_BLOCKED",
        "TOO_LARGE",
        "REDIRECT_ERROR",
        "REQUEST_ERROR",
        "NETWORK_ERROR",
        "RATE_LIMITED",
        "SERVICE_ERROR",
        "AMBIGUOUS",
        "ROLLED_BACK",
        "ROLLBACK_REQUIRED",
        "NEEDS_REVIEW",
    }
    groups = {
        "success": success,
        "failed": failed,
        "interaction": {"INTERACTION_REQUIRED", "AUTH_REQUIRED"},
        "partial": {"PARTIAL", "PERSISTENCE_INCOMPLETE"},
        "skipped": {"SKIP", "SKIPPED", "SKIPPED_TOO_LARGE", "CANCELLED"},
        "not_found": {"SI_NOT_FOUND"},
    }
    counts = {
        key: sum(r["status"] in states for r in rows) for key, states in groups.items()
    }
    return {"total": len(rows), **counts, "pending": len(rows) - sum(counts.values())}


def state_color(state):
    if state in {"COMPLETED", "VERIFIED", "PARSED", "PREPARED"}:
        return "teal-7"
    if state in {"FAILED", "ROLLBACK_REQUIRED"}:
        return "red-7"
    if state in {
        "PARTIAL",
        "INTERACTION_REQUIRED",
        "AUTH_REQUIRED",
        "INTERRUPTED",
        "NEEDS_REVIEW",
        "PERSISTENCE_INCOMPLETE",
    }:
        return "orange-8"
    return "blue-grey-6"


def task_state_text(job):
    return status_label(job.get("status", "UNKNOWN"))


def task_stage_text(job):
    """Describe recorded import outcomes and the scope of pending cancellation."""
    st = str(job.get("status") or "")
    if job.get("kind") == "import" and st in {"COMPLETED", "PARTIAL"}:
        result = job.get("result")
        items = result.get("items") if isinstance(result, dict) else None
        if isinstance(items, list):
            existing = sum(is_existing_import(item) for item in items)
            if existing:
                return f"文库已有 {existing} 份，未重复入库。"
    if st != "CANCEL_REQUESTED":
        stage = job.get("stage")
        if stage:
            return value_label(stage)
        if isinstance(job.get("result"), dict) and job["result"].get("needs_review"):
            return "需要重新核对；未自动重新下载正文"
        if st in {"QUEUED", "PAUSE_REQUESTED", "PAUSED", "CANCELLED"}:
            return status_label(st)
        return value_label(job.get("kind") or "")
    kind = job.get("kind")
    unit = {
        "acquisition": "论文",
        "acquire": "论文",
        "parse": "文件",
        "import": "文件",
        "translation": "标题批次",
        "research": "研究处理",
        "input_normalization": "模型请求",
    }.get(kind, "处理")
    message = f"正在等待当前操作到达安全边界；不会继续调度后续{unit}。"
    parameters = job.get("parameters") or {}
    parameters = parameters if isinstance(parameters, dict) else {}
    task = parameters.get("task") or {}
    task = task if isinstance(task, dict) else {}
    postprocess = parameters.get("postprocess") or {}
    postprocess = postprocess if isinstance(postprocess, dict) else {}
    translated = (
        parameters.get("title_translation")
        or postprocess.get("title_translation")
        or {}
    )
    translated = translated if isinstance(translated, dict) else {}
    remote = (
        kind in {"translation", "input_normalization"}
        or kind == "research"
        and (
            "planning_max_cost" in parameters
            or task.get("mode", "local") != "local"
            and task.get("allow_remote")
        )
        or translated.get("enabled")
        and translated.get("consent")
        or job.get("billing_uncertain")
    )
    if remote:
        message += "若模型请求已经发送，仍可能已计费，请在任务中心核对调用账本。"
    return message


def acquisition_retry_label(label, count):
    """Collapse only the generated retry prefix, retaining the base display name."""
    base = re.sub(r"^(?:重试\s*[0-9]+\s*篇\s*·\s*)+", "", label)
    return f"重试 {count} 篇 · {base or label}"


_RECOVERY_SCOPE_LABELS = {
    "si_only": "仅补取 SI",
    "main_failed": "仅重试失败正文",
    "selected_subset": "所选子集恢复",
    "all": "全部可重试项",
    "standalone_si": "独立 SI 恢复（正文未请求）",
    "inventory_repair": "仅重建本地 SI 清单",
}


def task_lineage(job: dict) -> dict:
    """Extract normalized parent-child recovery lineage metadata from a job receipt."""
    if not isinstance(job, dict):
        return {
            "has_lineage": False,
            "resume_of": None,
            "lineage_root_id": None,
            "recovery_scope": None,
            "recovery_scope_label": None,
            "checkpoint_source": None,
        }
    params = job.get("parameters")
    params = params if isinstance(params, dict) else {}
    raw_resume_of = job.get("resume_of") or params.get("source_job_id")
    resume_of = str(raw_resume_of).strip() if raw_resume_of else None
    raw_root = job.get("lineage_root_id") or params.get("lineage_root_id")
    lineage_root_id = str(raw_root).strip() if raw_root else None
    raw_scope = job.get("recovery_scope") or params.get("recovery_scope")
    recovery_scope = str(raw_scope).strip() if raw_scope else None
    raw_ckpt = job.get("checkpoint_source") or params.get("checkpoint_source")
    checkpoint_source = str(raw_ckpt).strip() if raw_ckpt else None
    has_lineage = bool(
        resume_of or lineage_root_id or recovery_scope or checkpoint_source
    )
    return {
        "has_lineage": has_lineage,
        "resume_of": resume_of,
        "lineage_root_id": lineage_root_id,
        "recovery_scope": recovery_scope,
        "recovery_scope_label": (
            _RECOVERY_SCOPE_LABELS.get(recovery_scope, recovery_scope)
            if recovery_scope
            else None
        ),
        "checkpoint_source": checkpoint_source,
    }
