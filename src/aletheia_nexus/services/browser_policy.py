"""Shared visible-browser policy for explicit acquisition and SI sessions."""

from pathlib import Path

from aletheia_nexus.acquire.access.browser import browser_profile_dir
from aletheia_nexus.acquire.access.models import BrowserAccessConfig
from aletheia_nexus.core.logging_utils import is_reparse_point


def interactive_browser_options() -> dict:
    return dict(
        profile_name="human-handoff",
        headless=False,
        interactive=True,
        launch_mode="auto",
        channel=None,
        use_system_proxy=None,
        direct_connection=False,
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
