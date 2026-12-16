"""Select safe runtimes without touching profiles or clearing download history."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aletheia_nexus.core.logging_utils import is_reparse_point

# Chromium issue 556160935: DevToolsDownloadManagerDelegate history-loading UAF.
_AFFECTED_DOWNLOAD_MAJORS = frozenset({152, 153, 154})
PROVENANCE_FILENAME = "an-runtime-provenance.json"
PROVENANCE_FORMAT = "an-runtime-provenance-v1"
_VERSION_4PART_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_VERIFICATION_MODES = frozenset(
    {
        "explicit_sha256",
        "manifest_sha256",
        "mirror_sha256_file",
        "windows_authenticode_and_pe_version",
    }
)


def affected_download_version(version: str) -> bool:
    try:
        return int(version.split(".", 1)[0]) in _AFFECTED_DOWNLOAD_MAJORS
    except (ValueError, AttributeError):
        return False


def sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file via bounded streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_version_tuple(version: str) -> tuple[int, int, int, int] | None:
    """Parse a strict 4-part dotted browser version ``a.b.c.d``."""
    if not isinstance(version, str) or not _VERSION_4PART_RE.fullmatch(version):
        return None
    parts = tuple(int(part) for part in version.split("."))
    return (parts[0], parts[1], parts[2], parts[3])


def windows_browser_version(
    path: Path, *, require_browser: bool = False
) -> tuple[int, int, int, int] | None:
    """Read PE VS_FIXEDFILEINFO 4-part version; never execute a binary."""
    if os.name != "nt" or not path.is_file() or is_reparse_point(path):
        return None
    try:
        api = ctypes.WinDLL("version", use_last_error=True)
        api.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        api.GetFileVersionInfoSizeW.restype = ctypes.c_uint32
        api.GetFileVersionInfoW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        api.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        size = api.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        data = ctypes.create_string_buffer(size)
        if not api.GetFileVersionInfoW(str(path), 0, size, data):
            return None
        value, length = ctypes.c_void_p(), ctypes.c_uint32()
        if not api.VerQueryValueW(
            data, "\\", ctypes.byref(value), ctypes.byref(length)
        ):
            return None
        if length.value < 16 or value.value is None:
            return None
        fixed = ctypes.string_at(value.value, 16)
        if int.from_bytes(fixed[:4], "little") != 0xFEEF04BD:
            return None
        if require_browser:
            # Read the executable's own metadata. Do not run a configured program
            # (even with --version) just to paint the settings card.
            if not api.VerQueryValueW(
                data,
                r"\VarFileInfo\Translation",
                ctypes.byref(value),
                ctypes.byref(length),
            ):
                return None
            if not value.value or length.value < 4:
                return None
            translation = ctypes.string_at(value.value, 4)
            lang, page = (
                int.from_bytes(translation[i : i + 2], "little") for i in (0, 2)
            )
            field = rf"\StringFileInfo\{lang:04x}{page:04x}\OriginalFilename"
            if not api.VerQueryValueW(
                data, field, ctypes.byref(value), ctypes.byref(length)
            ):
                return None
            if not value.value or not 1 <= length.value <= 256:
                return None
            original = (
                ctypes.wstring_at(value.value, length.value).rstrip("\0").casefold()
            )
            if original not in {"msedge.exe", "chrome.exe", "chromium.exe"}:
                return None
        ms = int.from_bytes(fixed[8:12], "little")
        ls = int.from_bytes(fixed[12:16], "little")
        return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except (OSError, AttributeError, ValueError):
        return None


def windows_browser_major(path: Path) -> int | None:
    """Read PE version resources; never execute a binary to inspect its version."""
    version = windows_browser_version(path)
    return version[0] if version is not None else None


def build_runtime_provenance(
    *,
    version: str,
    platform_name: str,
    executable_relpath: str,
    executable_sha256: str,
    archive_sha256: str,
    verification_mode: str,
    source_type: str,
    manifest_url: str,
    archive_url: str,
    proxy_used: bool,
    allow_fake_ip: bool,
    authenticode_verified: bool = False,
    authenticode_subject: str | None = None,
) -> dict[str, Any]:
    """Create the persisted integrity and provenance record for an AN runtime."""
    return {
        "format": PROVENANCE_FORMAT,
        "provenance_version": 1,
        "version": version,
        "platform": platform_name,
        "executable_relpath": executable_relpath,
        "executable_sha256": executable_sha256.lower(),
        "archive_sha256": archive_sha256.lower(),
        "verification_mode": verification_mode,
        "source_type": source_type,
        "manifest_url": manifest_url,
        "archive_url": archive_url,
        "proxy_used": bool(proxy_used),
        "proxy_dns_boundary": (
            "delegated_to_proxy_with_literal_ip_origin_and_redirect_validation"
            if proxy_used
            else "local_dns_and_hop_ssrf_validated"
        ),
        "allow_fake_ip": bool(allow_fake_ip),
        "authenticode_verified": bool(authenticode_verified),
        "authenticode_subject": authenticode_subject,
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }


def read_runtime_provenance(runtime_dir: Path) -> dict[str, Any] | None:
    """Read and minimally validate the runtime provenance JSON file."""
    provenance_path = runtime_dir / PROVENANCE_FILENAME
    if (
        not provenance_path.is_file()
        or is_reparse_point(runtime_dir)
        or is_reparse_point(provenance_path)
    ):
        return None
    try:
        payload = json.loads(provenance_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _has_reparse_ancestor(path: Path, stop_dir: Path) -> bool:
    """Return True if ``path`` or any intermediate segment up to ``stop_dir`` is a reparse point."""
    current = path
    resolved_stop = stop_dir.resolve()
    while True:
        if is_reparse_point(current):
            return True
        if current == stop_dir or current.resolve() == resolved_stop:
            return False
        parent = current.parent
        if parent == current:
            return True
        current = parent


def verify_portable_runtime_dir(
    runtime_dir: Path,
    *,
    expected_version: str | None = None,
    platform_name: str | None = None,
    major_probe: Callable[[Path], int | None] | None = None,
) -> Path | None:
    """Verify managed portable runtime provenance, executable SHA-256, and safety."""
    if not runtime_dir.is_dir() or is_reparse_point(runtime_dir):
        return None
    target_platform = platform_name
    if target_platform is None:
        if os.name == "nt":
            target_platform = "win64"
        elif sys.platform.startswith("linux"):
            target_platform = "linux64"
        else:
            return None
    if target_platform == "win64":
        expected_suffix = "chrome-win64/chrome.exe"
    elif target_platform == "linux64":
        expected_suffix = "chrome-linux64/chrome"
    else:
        return None

    if not runtime_dir.name.startswith("chrome-"):
        return None
    folder_version = runtime_dir.name.removeprefix("chrome-")
    version_tuple = parse_version_tuple(folder_version)
    if version_tuple is None:
        return None
    if version_tuple[0] < 155 or version_tuple[0] in _AFFECTED_DOWNLOAD_MAJORS:
        return None
    if expected_version is not None and folder_version != expected_version:
        return None

    provenance = read_runtime_provenance(runtime_dir)
    if provenance is None:
        return None
    if provenance.get("format") != PROVENANCE_FORMAT:
        return None
    if provenance.get("provenance_version") != 1:
        return None
    if provenance.get("version") != folder_version:
        return None
    if provenance.get("platform") != target_platform:
        return None
    if provenance.get("executable_relpath") != expected_suffix:
        return None

    verification_mode = provenance.get("verification_mode")
    if verification_mode not in _ALLOWED_VERIFICATION_MODES:
        return None
    source_type = provenance.get("source_type")
    if source_type not in {"official", "mirror"}:
        return None
    if source_type == "mirror":
        mirror_authenticode_ok = (
            target_platform == "win64"
            and provenance.get("authenticode_verified") is True
        )
        if verification_mode != "explicit_sha256" and not mirror_authenticode_ok:
            return None
    if verification_mode == "windows_authenticode_and_pe_version":
        if (
            target_platform != "win64"
            or provenance.get("authenticode_verified") is not True
        ):
            return None

    recorded_exe_sha = provenance.get("executable_sha256")
    recorded_archive_sha = provenance.get("archive_sha256")
    if not isinstance(recorded_exe_sha, str) or not _SHA256_HEX_RE.fullmatch(
        recorded_exe_sha
    ):
        return None
    if not isinstance(recorded_archive_sha, str) or not _SHA256_HEX_RE.fullmatch(
        recorded_archive_sha
    ):
        return None

    executable = runtime_dir / expected_suffix
    if not executable.is_file() or _has_reparse_ancestor(executable, runtime_dir):
        return None
    try:
        if not executable.resolve().is_relative_to(runtime_dir.resolve()):
            return None
        actual_exe_sha = sha256_file(executable)
    except OSError:
        return None
    if actual_exe_sha != recorded_exe_sha:
        return None

    if target_platform == "win64":
        probe = major_probe or windows_browser_major
        major = probe(executable)
        if (
            major is None
            or major != version_tuple[0]
            or major < 155
            or major in _AFFECTED_DOWNLOAD_MAJORS
        ):
            return None

    return executable


def installed_browser_candidates():
    """Stable channels only; preview browsers require an explicit channel.

    Prefer Chrome over Edge when both are installed and safe: Chrome's built-in
    PDF viewer renders its local save control directly in background tabs
    without auto-hiding the toolbar or opening an auxiliary downloads-hub tab,
    while Edge remains the automatic fallback on Edge-only Windows hosts.
    """
    for channel, vendor, product, binary in (
        ("chrome", "Google", "Chrome", "chrome.exe"),
        ("msedge", "Microsoft", "Edge", "msedge.exe"),
    ):
        for root in (
            Path.home() / "AppData/Local",
            Path("C:/Program Files (x86)"),
            Path("C:/Program Files"),
        ):
            yield channel, root / vendor / product / "Application" / binary


def fixed_installed_browser() -> tuple[str, Path] | None:
    if os.name == "nt":
        for channel, path in installed_browser_candidates():
            major = windows_browser_major(path)
            if major is not None and major >= 155:
                return channel, path
    return None


def safe_installed_browser() -> tuple[str, Path] | None:
    """Return an installed Edge/Chrome binary outside the affected 152-154 range."""
    fixed = fixed_installed_browser()
    if fixed is not None:
        return fixed
    if os.name == "nt":
        for channel, path in installed_browser_candidates():
            major = windows_browser_major(path)
            if major is not None and major not in _AFFECTED_DOWNLOAD_MAJORS:
                return channel, path
        return None
    if sys.platform == "darwin":
        for channel, product, binary in (
            ("chrome", "Google Chrome.app", "Google Chrome"),
            ("msedge", "Microsoft Edge.app", "Microsoft Edge"),
        ):
            candidate = Path("/Applications") / product / "Contents/MacOS" / binary
            if candidate.is_file():
                return channel, candidate
        return None
    if sys.platform.startswith("linux"):
        # PATH only confirms that a launcher exists. Prefer AN's validated
        # runtime when provisioned. Explicit channels and paths still win.
        if fixed_portable_browser() is not None:
            return None
        for channel, binary in (
            ("chrome", "google-chrome"),
            ("chrome", "google-chrome-stable"),
            ("msedge", "microsoft-edge"),
            ("msedge", "microsoft-edge-stable"),
        ):
            found = shutil.which(binary)
            if found:
                candidate = Path(found)
                if candidate.is_file():
                    return channel, candidate
    return None


def is_headless_shell_executable(path: str | Path | None) -> bool:
    """Return True when a binary path points to Chromium's headless shell (no PDF viewer)."""
    if path is None:
        return False
    text = str(path).casefold()
    return "headless_shell" in text or "headless-shell" in text


def resolve_managed_browser_launch(
    playwright_chromium: Any = None,
    *,
    headless: bool = True,
    channel: str | None = None,
    executable_path: str | Path | None = None,
    default_channel_fn: Callable[[], str | None] | None = None,
    portable_browser_fn: Callable[[], Path | None] | None = None,
) -> tuple[dict[str, object], dict[str, Any]]:
    """Select a managed Playwright Chromium launch target with native PDF viewer awareness.

    In Playwright >= 1.49, bare ``headless=True`` defaults to ``chromium_headless_shell``,
    which lacks Chromium's built-in PDF viewer extension. When full Playwright Chromium is
    installed locally, prefer ``channel='chromium'`` (new headless full Chromium) so inline
    PDF viewing and native viewer save controls work reliably without switching engines.
    """
    launch_kwargs: dict[str, object] = {"headless": bool(headless)}
    if executable_path:
        exe_str = str(executable_path)
        shell_only = is_headless_shell_executable(exe_str)
        launch_kwargs["executable_path"] = exe_str
        return launch_kwargs, {
            "source": "explicit_executable_path",
            "executable_path": exe_str,
            "channel": None,
            "pdf_viewer_capable": not shell_only,
            "reason": (
                "headless_shell_lacks_native_pdf_viewer"
                if shell_only
                else "explicit_executable_selected"
            ),
        }

    if channel:
        launch_kwargs["channel"] = channel
        return launch_kwargs, {
            "source": "explicit_channel",
            "executable_path": None,
            "channel": channel,
            "pdf_viewer_capable": True,
            "reason": "explicit_channel_selected",
        }

    get_default_channel = default_channel_fn
    if get_default_channel is None:

        def get_default_channel() -> str | None:
            selected = fixed_installed_browser() or safe_installed_browser()
            return selected[0] if selected else None

    get_portable = portable_browser_fn or fixed_portable_browser

    auto_channel = None if headless else get_default_channel()
    portable = None if auto_channel else get_portable()
    if portable:
        exe_str = str(portable)
        launch_kwargs["executable_path"] = exe_str
        return launch_kwargs, {
            "source": "fixed_portable_browser",
            "executable_path": exe_str,
            "channel": None,
            "pdf_viewer_capable": not is_headless_shell_executable(exe_str),
            "reason": "verified_portable_runtime_selected",
        }

    if auto_channel:
        launch_kwargs["channel"] = auto_channel
        return launch_kwargs, {
            "source": "safe_installed_channel",
            "executable_path": None,
            "channel": auto_channel,
            "pdf_viewer_capable": True,
            "reason": "safe_installed_browser_channel_selected",
        }

    if headless and playwright_chromium is not None:
        pw_exe = getattr(playwright_chromium, "executable_path", None)
        if (
            isinstance(pw_exe, str)
            and pw_exe.strip()
            and not is_headless_shell_executable(pw_exe)
            and Path(pw_exe).is_file()
        ):
            launch_kwargs["channel"] = "chromium"
            return launch_kwargs, {
                "source": "playwright_full_chromium",
                "executable_path": pw_exe,
                "channel": "chromium",
                "pdf_viewer_capable": True,
                "reason": "full_chromium_headless_new_for_pdf_viewer_support",
            }

    return launch_kwargs, {
        "source": "playwright_default",
        "executable_path": None,
        "channel": None,
        "pdf_viewer_capable": not headless,
        "reason": (
            "headless_default_may_lack_native_pdf_viewer"
            if headless
            else "playwright_headed_default"
        ),
    }


def fixed_portable_browser() -> Path | None:
    """Use only an already-provisioned, integrity-verified AN Chrome for Testing runtime."""
    if os.name == "nt":
        platform_name = "win64"
    elif sys.platform.startswith("linux"):
        platform_name = "linux64"
    else:
        return None
    root = Path.home() / ".aletheia-nexus/browser-runtimes"
    if not root.is_dir() or is_reparse_point(root):
        return None
    candidates: list[tuple[tuple[int, int, int, int], Path]] = []
    for runtime_dir in root.glob("chrome-*"):
        verified = verify_portable_runtime_dir(
            runtime_dir,
            platform_name=platform_name,
            major_probe=windows_browser_major if platform_name == "win64" else None,
        )
        if verified is None:
            continue
        version_tuple = parse_version_tuple(runtime_dir.name.removeprefix("chrome-"))
        if version_tuple is None:
            continue
        candidates.append((version_tuple, verified))
    return (
        max(candidates, key=lambda item: (item[0], str(item[1])))[1]
        if candidates
        else None
    )
