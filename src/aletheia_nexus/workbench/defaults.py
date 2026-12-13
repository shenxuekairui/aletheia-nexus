"""First-use UI preferences; CLI/MCP engine defaults remain unchanged."""

import os
from importlib.util import find_spec
from pathlib import Path

from aletheia_nexus.acquire.access.browser import browser_profile_dir
from aletheia_nexus.acquire.access.browser_engine.runtime import (
    fixed_installed_browser,
    fixed_portable_browser,
)
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.core.logging_utils import is_reparse_point, redact_sensitive

from .acquisition import get_acquisition_defaults


class _Missing:
    def __deepcopy__(self, memo):
        return self


_MISSING = _Missing()


def ui_acquisition_defaults():
    """Public routes first, followed by an ordinary visible AN browser."""
    values = get_acquisition_defaults()
    values.update(
        public_only=False,
        browser_enabled=True,
        auto_official_api=False,
        interaction_policy="wait",
        interaction_timeout=0.0,
        bulk_interval=1.0,
    )
    values["browser"].update(
        profile_name="human-handoff",
        headless=False,
        interactive=True,
        launch_mode="auto",
        channel=None,
        use_system_proxy=None,
        direct_connection=False,
    )
    return values


def browser_access_allowed(parameters=None) -> bool:
    """Return True only when browser access is explicitly permitted by policy."""
    if not isinstance(parameters, dict):
        return False
    return bool(parameters.get("browser_enabled")) and not bool(
        parameters.get("public_only")
    )


def validate_browser_profile_policy(
    browser_config_or_name: BrowserAccessConfig | str | None,
    *,
    profile_root: str | Path | None = None,
) -> Path:
    """Validate selected browser profile name/root/path without silent fallback."""
    if isinstance(browser_config_or_name, BrowserAccessConfig):
        config = browser_config_or_name
        raw_root = config.profile_root
    else:
        if (
            not isinstance(browser_config_or_name, str)
            or not browser_config_or_name.strip()
        ):
            raise ValueError(
                "浏览器会话名称（profile_name）必须为非空字符串；不会静默回退到其他会话。"
            )
        raw_root = profile_root
        if raw_root is not None and isinstance(raw_root, str) and not raw_root.strip():
            raise ValueError("浏览器会话根目录（profile_root）不能为空白。")
        config = BrowserAccessConfig(
            profile_name=browser_config_or_name.strip(),
            profile_root=raw_root,
        )
    if (
        config.profile_root is not None
        and isinstance(config.profile_root, str)
        and not config.profile_root.strip()
    ):
        raise ValueError("浏览器会话根目录（profile_root）不能为空白。")
    profile_dir = browser_profile_dir(config)
    root_dir = profile_dir.parent
    for part in (profile_dir, *profile_dir.parents):
        try:
            linked = is_reparse_point(part)
        except OSError as exc:
            raise ValueError(
                f"无法检查浏览器会话路径安全性（{part}：{type(exc).__name__}）；不会静默回退到其他会话。"
            ) from exc
        if linked:
            raise ValueError(
                f"浏览器会话路径包含符号链接或目录联接（{part}），已拒绝使用且不会静默回退到其他会话。"
            )
    if root_dir.exists() and not root_dir.is_dir():
        raise ValueError(
            f"浏览器会话根目录不是有效目录（{root_dir}），请检查配置；不会静默回退到其他会话。"
        )
    if profile_dir.exists() and not profile_dir.is_dir():
        raise ValueError(
            f"浏览器会话路径不是目录（{profile_dir}），请检查或重新选择；不会静默回退到其他会话。"
        )
    return profile_dir


def browser_profile_choices(browserconfig=None):
    """List safe first-level profile names without opening authentication data.

    An absent current directory remains a choice: only an explicit acquisition
    may create it. Invalid or linked saved values remain in ``current`` with a
    warning instead of silently selecting a different identity.
    """
    if browserconfig is None:
        browserconfig = ui_acquisition_defaults()["browser"]
    if isinstance(browserconfig, BrowserAccessConfig):
        current, profile_root = browserconfig.profile_name, browserconfig.profile_root
    else:
        current = browserconfig.get("profile_name", BrowserAccessConfig().profile_name)
        profile_root = browserconfig.get("profile_root")
    config = BrowserAccessConfig(profile_root=profile_root)
    root = browser_profile_dir(config).parent.absolute()
    result = {
        "options": [],
        "current": current,
        "root": str(root),
        "message": (
            "选择已有会话可复用该目录中的登录状态；新会话首次可能需要登录。"
            "不会复制认证内容，也不代表已有机构访问权限。"
            "同一会话正在被其他获取任务使用时，请等待完成或选择其他会话。"
        ),
        "warnings": [],
    }

    def linked(path):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            return True
        try:
            return is_reparse_point(path)
        except OSError:
            return False

    def valid_name(name):
        try:
            browser_profile_dir(BrowserAccessConfig(profile_name=name))
        except (TypeError, ValueError):
            return False
        return True

    if not valid_name(current):
        result["warnings"].append("已保存的会话名称无效，请检查后再获取；未替换原值。")
    else:
        result["options"].append(current)
    try:
        if any(linked(path) for path in (root, *root.parents)):
            result["warnings"].append(
                "会话根目录包含符号链接或目录联接，未读取其中的会话列表。"
            )
            return result
        if root.exists() and not root.is_dir():
            result["warnings"].append(
                "会话根目录不是有效目录，请检查配置；未替换已保存值。"
            )
            return result
        if valid_name(current) and (
            linked(root / current)
            or ((root / current).exists() and not (root / current).is_dir())
        ):
            result["options"].remove(current)
            result["warnings"].append(
                "当前会话目录无效或为符号链接/目录联接，请检查路径；未替换已保存值。"
            )
        for entry in root.iterdir():
            if valid_name(entry.name) and not linked(entry) and entry.is_dir():
                result["options"].append(entry.name)
    except FileNotFoundError:
        pass  # First use: do not create a root merely to populate a selector.
    except OSError as exc:
        result["warnings"].append(
            f"无法读取现有会话目录（{type(exc).__name__}）；已保留当前会话设置。"
        )
    result["options"] = sorted(
        set(result["options"]), key=lambda name: (name.casefold(), name)
    )
    return result


def resolve_browser_profile_selector(acq_params=None, *, choices_fn=None) -> dict:
    """Resolve browser profile UI options & policy without leaking saved sessions into restricted modes."""
    params = acq_params if isinstance(acq_params, dict) else {}
    browser_allowed = browser_access_allowed(params)
    browser_cfg = (
        params.get("browser") if isinstance(params.get("browser"), dict) else None
    )
    top_profile = params.get("browser_profile")
    if browser_cfg is not None:
        lookup_cfg = browser_cfg
    elif top_profile is not None:
        lookup_cfg = {"profile_name": top_profile}
    else:
        lookup_cfg = None

    picker = choices_fn or browser_profile_choices
    if lookup_cfg is not None:
        try:
            choices = picker(lookup_cfg)
        except TypeError:
            choices = picker()
    else:
        choices = picker()
    choices_dict = choices if isinstance(choices, dict) else {}
    raw_options = choices_dict.get("options") or []
    available_profiles = {
        str(name): str(name) for name in raw_options if isinstance(name, str) and name
    }
    if browser_cfg is not None and "profile_name" in browser_cfg:
        saved_profile = browser_cfg.get("profile_name")
    elif "browser_profile" in params:
        saved_profile = params.get("browser_profile")
    else:
        saved_profile = choices_dict.get("current")

    warnings = [str(w) for w in (choices_dict.get("warnings") or []) if w]
    if not browser_allowed:
        return {
            "browser_allowed": False,
            "profiles": {},
            "available_profiles": available_profiles,
            "selected": None,
            "saved_profile": saved_profile,
            "valid": not warnings,
            "warnings": warnings,
            "message": "当前仅使用公开来源或已关闭受控浏览器，本次不会使用任何浏览器会话。",
            "current": choices_dict.get("current"),
        }

    profile_valid = (
        isinstance(saved_profile, str)
        and saved_profile in available_profiles
        and not warnings
    )
    if profile_valid and choices_fn is None:
        try:
            validate_browser_profile_policy(
                saved_profile,
                profile_root=browser_cfg.get("profile_root") if browser_cfg else None,
            )
        except ValueError as exc:
            profile_valid = False
            warnings.append(str(exc))

    if not profile_valid:
        if not warnings:
            warnings.append(
                "当前配置的浏览器会话无效或不可用，不会静默回退到其他会话，请检查或重新选择。"
            )
        return {
            "browser_allowed": True,
            "profiles": available_profiles,
            "available_profiles": available_profiles,
            "selected": None,
            "saved_profile": saved_profile,
            "valid": False,
            "warnings": warnings,
            "message": str(choices_dict.get("message") or ""),
            "current": choices_dict.get("current"),
        }

    return {
        "browser_allowed": True,
        "profiles": available_profiles,
        "available_profiles": available_profiles,
        "selected": saved_profile,
        "saved_profile": saved_profile,
        "valid": True,
        "warnings": warnings,
        "message": str(choices_dict.get("message") or ""),
        "current": choices_dict.get("current"),
    }


def ui_workflow_defaults():
    """Native local parsing is automatic; OCR and paid translation stay opt-in."""
    return {
        "template": "{year}-{journal}-{title_zh}",
        "folder": "",
        "tags": [],
        "collection": "",
        "auto_parse": True,
        "title_translation": {"enabled": False},
    }


def bootstrap_ui_defaults(settings):
    """Initialize missing sections only; an explicit empty section also counts.

    SettingsStore deep-copies fallback values, hence the identity-preserving
    sentinel. In particular, None/{} are not mistaken for an absent preference.
    Existing presets and saved task parameters are never rewritten.
    """
    initialized, preserved = [], []
    for section, factory in (
        ("acquisition", ui_acquisition_defaults),
        ("acquisition_workflow", ui_workflow_defaults),
    ):
        if settings.get(section, _MISSING) is _MISSING:
            settings.set(section, factory())
            initialized.append(section)
        else:
            preserved.append(section)
    return {"initialized": initialized, "preserved": preserved}


_BROWSER_READINESS_ACTIONS = (
    "① 直接复用本机已安装的 Microsoft Edge 或 Google Chrome（≥155 安全版本），无需额外下载；",
    "② 若自动识别未命中，可在下方“论文获取习惯 → 自定义本地浏览器程序路径”手动指定 msedge.exe / chrome.exe；",
    "③ 校园网或内网环境需要部署独立便携浏览器时，可执行：aletheia-nexus browser-install --proxy <代理地址> 或 --mirror-base-url <镜像地址>。",
)


def validate_custom_browser_executable(raw_path: str | Path | None) -> str | None:
    """Validate optional browser.executable_path is an existing regular non-linked file."""
    if raw_path is None:
        return None
    text = str(raw_path).strip()
    if not text:
        return None
    candidate = Path(text).expanduser()
    for part in (candidate, *candidate.parents):
        if is_reparse_point(part):
            raise ValueError("自定义浏览器路径不能包含符号链接或 Windows 目录联接。")
    abs_candidate = Path(os.path.abspath(candidate))
    for part in (abs_candidate, *abs_candidate.parents):
        if is_reparse_point(part):
            raise ValueError("自定义浏览器路径不能包含符号链接或 Windows 目录联接。")
    if not abs_candidate.exists() or not abs_candidate.is_file():
        raise ValueError(
            "指定的浏览器程序路径不存在或不是常规文件，请检查后重试，或留空以恢复自动检测。"
        )
    return str(abs_candidate)


def _detect_read_only_browser(executable: str | None = None) -> tuple[str | None, bool]:
    """Read-only check of configured executable or fixed system/portable browser."""
    if executable:
        try:
            validated = validate_custom_browser_executable(executable)
        except ValueError:
            return None, False
        if validated is not None:
            return str(redact_sensitive(validated)), True
        return None, False
    try:
        installed = fixed_installed_browser()
        if isinstance(installed, tuple) and len(installed) >= 2 and installed[1]:
            return str(redact_sensitive(str(installed[1]))), True
        if installed is not None and not isinstance(installed, tuple):
            return str(redact_sensitive(str(installed))), True
    except OSError:
        pass
    try:
        portable = fixed_portable_browser()
        if portable is not None:
            return str(redact_sensitive(str(portable))), True
    except OSError:
        pass
    return None, False


def browser_readiness(parameters=None):
    """Read-only prerequisites, never launch/connect/login or infer entitlement.

    A detected Python dependency is not proof that a browser runtime, profile,
    institution or publisher will allow access. Actual launch keeps the native
    runtime/version guards. The UI should display ``message`` rather than the
    internal status code and can still use public routes when this is missing.
    """
    values = ui_acquisition_defaults() if parameters is None else parameters
    enabled = bool(values.get("browser_enabled") and not values.get("public_only"))
    browser = values.get("browser") or {}
    executable = browser.get("executable_path")
    actions = list(_BROWSER_READINESS_ACTIONS)
    result = {
        "enabled": enabled,
        "runtime_checked": False,
        "institutional_access_verified": False,
        "actions": actions,
    }
    if not enabled:
        return {
            **result,
            "status": "DISABLED",
            "status_label": "仅公开来源（浏览器未启用）",
            "tone": "neutral",
            "detected_executable": None,
            "dependency_installed": None,
            "message": "当前仅使用公开来源；需要机构回退时可选择公开与机构浏览器。",
        }
    if find_spec("playwright") is None:
        detected_exe, _ = _detect_read_only_browser(executable)
        return {
            **result,
            "status": "DEPENDENCY_MISSING",
            "status_label": "缺少 Playwright 依赖",
            "tone": "warn",
            "detected_executable": detected_exe,
            "dependency_installed": False,
            "message": (
                "机构浏览器缺少 Playwright 依赖；公开来源仍可先行。"
                "请在本分支项目目录安装 UI 依赖后重启，或按安装说明配置浏览器。"
            ),
            "install_command": 'python -m pip install -e ".[ui]"',
        }
    if executable:
        try:
            validated_exe = validate_custom_browser_executable(executable)
        except ValueError:
            validated_exe = None
        if validated_exe is None:
            return {
                **result,
                "status": "EXECUTABLE_MISSING",
                "status_label": "指定浏览器路径无效或缺失",
                "tone": "danger",
                "detected_executable": None,
                "dependency_installed": True,
                "message": "指定的浏览器程序不存在（或路径包含符号链接/目录联接）。请修正程序路径，或清空该覆盖以恢复自动选择本机浏览器。",
            }
    detected_exe, has_runtime = _detect_read_only_browser(executable)
    if browser.get("headless") or not browser.get("interactive", True):
        return {
            **result,
            "status": "MANUAL_LOGIN_NOT_VISIBLE",
            "status_label": "非可见窗口模式（无法人工登录）",
            "tone": "warn",
            "detected_executable": detected_exe,
            "dependency_installed": True,
            "message": (
                "当前配置不能在可见窗口完成新的人工登录。已有会话仍需核验；"
                "需要登录或验证码时，请启用可见、可交互的浏览器。"
            ),
        }
    if executable:
        status_label = "已指定自定义浏览器"
        tone = "ok"
    elif has_runtime:
        status_label = "已就绪（检测到可用安全浏览器）"
        tone = "ok"
    else:
        status_label = "未检测到本机/便携安全浏览器"
        tone = "warn"
    return {
        **result,
        "status": "READY_TO_ATTEMPT",
        "status_label": status_label,
        "tone": tone,
        "detected_executable": detected_exe,
        "dependency_installed": True,
        "message": (
            "公开来源先行；必要时尝试打开 AN 独立浏览器，自动选择本机 Chrome/Edge 或已配置运行时。"
            "首次登录或验证由你在可见窗口完成；完成后按下方设置自动检测或手动继续，也可跳过或取消。"
            "浏览器运行时、安全版本与合法访问权限仍在使用时核验。"
        ),
    }
