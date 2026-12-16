"""Actionable messages for acquisition, cancellation and processing errors."""

import ast
import errno
import json
from copy import deepcopy
from pathlib import Path
from threading import Event

import httpx
import pytest

from aletheia_nexus.content.errors import ParserInputError, ParserInputErrorCode
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.workbench.jobs import TaskManager
from aletheia_nexus.workbench.messages import error_record, user_message
from aletheia_nexus.workbench.task_view import acquisition_retry_label, task_stage_text


# The parser gate tests the individual codes. Here each recovery action is distinct.
@pytest.mark.parametrize(
    "code,action",
    [
        (ParserInputErrorCode.PDF_NOT_FOUND, "文件是否被移动"),
        (ParserInputErrorCode.SIDECAR_NOT_FOUND, "恢复原始来源文件"),
        (ParserInputErrorCode.UNVERIFIED_PATH, "来源核验"),
        (ParserInputErrorCode.INVALID_SIDECAR, "恢复对应的原始记录"),
        (ParserInputErrorCode.PDF_UNREADABLE, "下载是否完整"),
        (ParserInputErrorCode.IDENTITY_NOT_MATCHED, "核对 DOI"),
        (ParserInputErrorCode.DOCUMENT_NOT_ARTICLE, "不能作为独立正文"),
        (ParserInputErrorCode.DOI_MISMATCH, "核对文献身份"),
        (ParserInputErrorCode.PDF_HASH_MISMATCH, "恢复正确文件"),
        (ParserInputErrorCode.PAGE_COUNT_MISMATCH, "恢复原始 PDF"),
    ],
)
def test_parser_identity_failures_have_chinese_recovery_without_changing_code(
    code, action
):
    original = ParserInputError(code, "original source detail")
    record = error_record(original)
    assert record["known"]
    assert record["code"] == code.value
    assert record["raw"] == str(original)
    assert action in record["message"]
    assert original.code == code and original.detail == "original source detail"


@pytest.mark.parametrize(
    "code,expected",
    [
        ("cost_budget_exhausted", "费用"),
        ("call_budget_exhausted", "请求次数"),
        ("cost_estimate_unavailable", "可能已计费"),
        ("timeout", "可能已计费"),
        ("missing_api_key", "系统环境"),
        ("title_translation_remote_consent_required", "尚未授权"),
        ("translation_identity_mismatch", "编号"),
        ("AUTH_REQUIRED", "认证"),
        ("INTERACTION_REQUIRED", "人工"),
        ("AMBIGUOUS", "人工确认"),
        ("UNSAFE_URL", "安全"),
        ("BROWSER_UNAVAILABLE", "浏览器"),
    ],
)
def test_important_codes_explain_actual_cause_and_next_step(code, expected):
    error = ProcessingError(code)
    assert expected in user_message(error)
    assert error.code == code


def test_dynamic_file_risk_retains_actual_path_and_safe_recovery():
    path = r"F:\文献库\化学\paper.pdf"
    message = user_message(ValueError("source changed after preview: " + path))
    assert path in message and "重新" in message
    record = error_record("legacy explicit references require review: " + path)
    assert (
        record["known"] and path in record["message"] and "已拒绝" in record["message"]
    )


@pytest.mark.parametrize(
    "error,expected",
    [
        (FileNotFoundError(errno.ENOENT, "not found", "paper.pdf"), "找不到"),
        (PermissionError(errno.EACCES, "permission denied", "paper.pdf"), "权限"),
        (OSError(errno.ENOSPC, "disk full"), "空间不足"),
        (OSError(errno.EXDEV, "cross-device link"), "文件系统"),
        (ModuleNotFoundError("No module named optional_component"), "组件"),
        (httpx.ReadTimeout("original timeout detail"), "可能已计费"),
    ],
)
def test_operating_system_and_dependency_errors_are_actionable(error, expected):
    record = error_record(error)
    assert record["known"] and expected in record["message"]
    assert record["raw"] == str(error)


def test_unknown_error_preserves_complete_diagnostic_and_requires_review():
    original = RuntimeError("new unsupported failure: block 17 became unavailable")
    record = error_record(original)
    assert not record["known"]
    assert record["raw"] == str(original) and record["code"] == "RuntimeError"
    assert "原始诊断" in record["message"]
    assert str(original) not in user_message(original)
    assert str(original) in user_message(original, include_detail=True)


def test_credentials_are_redacted_in_messages_and_expert_diagnostics(monkeypatch):
    secret = "secret-test-deepseek-key-123"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)
    original = RuntimeError(
        "failed with " + secret + " Authorization: Bearer token123456789"
    )
    record = error_record(original)
    assert secret not in json.dumps(record)
    assert "token123456789" not in json.dumps(record)
    assert secret not in user_message(original, include_detail=True)


def test_json_error_and_numeric_parameter_details_remain_specific():
    try:
        json.loads('{"a":}')
    except json.JSONDecodeError as exc:
        assert "第 1 行、第 6 列" in user_message(exc)
    assert "0.25–0.75" in user_message(
        "column_split_ratio must be between 0.25 and 0.75"
    )
    assert "正整数" in user_message("max_pages must be a positive integer")
    assert "不能为负数" in user_message("min_native_characters cannot be negative")
    assert "300" in user_message("OCR dpi must be at least 300")


@pytest.mark.parametrize(
    "raw,secret",
    [
        ('{"api_key": "another-secret-123"}', "another-secret-123"),
        ("https://name:secret-pass@service.test/data", "secret-pass"),
        ("request https://service.test/?api_key=private-value&x=2", "private-value"),
        ("Authorization: Basic cHJpdmF0ZTpwYXNz", "cHJpdmF0ZTpwYXNz"),
        ("Cookie: session=private-session", "private-session"),
    ],
)
def test_credentials_in_raw_headers_and_urls_are_never_exposed(raw, secret):
    result = error_record(RuntimeError(raw))
    assert secret not in json.dumps(result)
    assert secret not in user_message(RuntimeError(raw), include_detail=True)


def test_chinese_file_path_does_not_misclassify_unknown_english_error_as_translated():
    result = error_record(
        RuntimeError(r"unexpected storage failure at F:\中文文库\paper.pdf")
    )
    assert not result["known"]
    assert "unexpected" not in result["message"]
    assert "unexpected" in result["raw"]


def test_current_backend_literal_errors_are_all_localized():
    # Protect the ordinary UI boundary as application services evolve. Codes and
    # the original diagnostics stay untouched; this is not a snapshot of wording.
    package = Path(__file__).parents[2] / "src/aletheia_nexus/workbench"
    missing = []
    for path in package.glob("*.py"):
        if path.name.startswith("ui") or path.name in {"messages.py", "labels.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                not isinstance(node, ast.Raise)
                or not isinstance(node.exc, ast.Call)
                or not node.exc.args
            ):
                continue
            value = node.exc.args[0]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                if not error_record(ValueError(value.value))["known"]:
                    missing.append((path.name, value.value))
    assert missing == []


CODES = [
    ("NativePdfViewerCaptureUnavailable", "安全捕获"),
    ("NativePdfViewerOwnedTargetNotFound", "可靠关联"),
    ("NativePdfViewerTargetAmbiguous", "无法唯一确认"),
    ("NativePdfViewerTargetNotFound", "没有找到"),
    ("NativePdfViewerLocalSaveControlUnavailable", "本机保存控件"),
    ("NativePdfViewerLocalSaveNotAcknowledged", "没有确认操作开始"),
    ("NativePdfViewerOwnedDownloadIncomplete", "尚未完整交付"),
    ("NativePdfViewerSaveDeadlineExceeded", "达到本次时限"),
    ("NativePdfViewerDownloadSizeLimit", "超过本次大小上限"),
    ("NativePdfViewerNonPdfDelivery", "不是可识别的 PDF"),
]


@pytest.mark.parametrize("code,expected", CODES)
def test_exact_delivery_code_is_translated_without_mutating_native_diagnostic(
    code, expected
):
    record = error_record(code)
    assert record["known"] and expected in record["message"]
    assert record["raw"] == code
    assert "请" in record["message"]
    assert "已获得" not in record["message"] and "正文已验证" not in record["message"]
    assert code not in user_message(code)
    assert code in user_message(code, include_detail=True)


def test_save_error_uses_existing_colon_code_mechanism_and_keeps_cause():
    exception_type = "UnexpectedFixtureFailure"
    raw = "NativePdfViewerSaveError:" + exception_type
    record = error_record(ValueError(raw))
    assert record["known"] and "保存过程中发生异常" in record["message"]
    assert "尚未确认文件交付" in record["message"]
    assert record["raw"] == raw
    assert exception_type in user_message(raw, include_detail=True)
    assert exception_type not in user_message(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "NativePdfViewerTargetNotFoundOther",
        "NativePdfViewerSaveErrorOther:TimeoutError",
        "UnrelatedPrefix:NativePdfViewerTargetNotFound",
    ],
)
def test_similar_or_unknown_errors_are_not_broadly_swallowed(raw):
    record = error_record({"code": raw, "message": raw})
    assert record["known"] is False
    assert record["raw"] == raw and "原始诊断" in record["message"]


def test_save_error_diagnostics_keep_existing_credential_redaction(monkeypatch):
    secret = "fixture-native-viewer-secret-key"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)
    record = error_record("NativePdfViewerSaveError:RuntimeError " + secret)
    assert record["known"]
    assert secret not in json.dumps(record)
    assert "[已隐藏凭据]" in record["raw"]


@pytest.mark.parametrize(
    "kind,parameters",
    [
        (
            "acquisition",
            {
                "postprocess": {
                    "title_translation": {"enabled": False, "consent": False}
                }
            },
        ),
        (
            "acquisition",
            {"postprocess": {"title_translation": {"enabled": True, "consent": False}}},
        ),
        ("parse", {}),
        ("import", {}),
        ("research", {"model": {"name": "fixture-only"}, "budget": {"max_cost": 1}}),
        ("research", {"task": {"mode": "local", "allow_remote": False}}),
    ],
)
def test_local_and_unauthorized_work_has_only_safe_boundary_instructions(
    kind, parameters
):
    receipt = {
        "kind": kind,
        "status": "CANCEL_REQUESTED",
        "parameters": parameters,
        "stage": "正在等待当前操作结束；远程请求可能已计费",
    }
    original = deepcopy(receipt)
    text = task_stage_text(receipt)
    assert "安全边界" in text and "不会继续调度" in text
    assert "计费" not in text and "模型请求" not in text
    assert receipt == original  # Old diagnostic bytes stay unchanged.


@pytest.mark.parametrize(
    "receipt",
    [
        {"kind": "translation"},
        {"kind": "input_normalization"},
        {"kind": "research", "parameters": {"planning_max_cost": 0.1}},
        {
            "kind": "research",
            "parameters": {"task": {"mode": "parsed", "allow_remote": True}},
        },
        {
            "kind": "acquisition",
            "parameters": {
                "postprocess": {"title_translation": {"enabled": True, "consent": True}}
            },
        },
        {
            "kind": "import",
            "parameters": {"title_translation": {"enabled": True, "consent": True}},
        },
        {"kind": "acquisition", "billing_uncertain": True},
    ],
)
def test_model_work_preserves_conditional_billing_notice(receipt):
    text = task_stage_text({**receipt, "status": "CANCEL_REQUESTED"})
    assert "若模型请求已经发送" in text and "调用账本" in text


def test_manager_persists_true_acquisition_cancellation_stage(tmp_path):
    manager = TaskManager(tmp_path)
    entered, release = Event(), Event()

    def worker(context):
        entered.set()
        assert release.wait(3)
        context.checkpoint()
        return {"status": "COMPLETED"}

    try:
        receipt = manager.submit(
            "acquisition",
            "合成取消边界",
            [],
            worker,
            parameters={"postprocess": {"title_translation": {"enabled": False}}},
        )
        assert entered.wait(2)
        cancelled = manager.control(receipt["id"], "cancel")
        assert cancelled["status"] == "CANCEL_REQUESTED"
        assert "后续论文" in cancelled["stage"] and "计费" not in cancelled["stage"]
    finally:
        release.set()
        manager.close(wait=True)


@pytest.mark.parametrize(
    "label,expected",
    [
        ("获取 25 篇论文", "获取 25 篇论文"),
        ("重试1篇 · 重试 2 篇 · 获取25篇论文", "获取25篇论文"),
        ("我的重试1篇 · 特定研究", "我的重试1篇 · 特定研究"),
        ("重试问题记录", "重试问题记录"),
    ],
)
def test_retry_display_label_does_not_accumulate_generated_prefixes(label, expected):
    assert acquisition_retry_label(label, 3) == "重试 3 篇 · " + expected
    assert (
        acquisition_retry_label(acquisition_retry_label(label, 3), 1)
        == "重试 1 篇 · " + expected
    )
