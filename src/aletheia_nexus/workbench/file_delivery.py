"""Capability-only file delivery, tag splitting, and bounded safe folder browsing."""

from __future__ import annotations

import os
import secrets
import stat
from collections import OrderedDict, deque
from pathlib import Path
from threading import RLock
from typing import Any

from aletheia_nexus.core.organization import normalize_folder

_INTERNAL = {
    "si",
    "json",
    ".an-workbench",
    ".aletheia-nexus",
    ".git",
    "__pycache__",
    "_unverified",
    "_browser-downloads",
    "_tmp",
}


class FileRegistry:
    """Serve only individually selected, root-checked files; never mount a tree."""

    def __init__(self, roots, *, max_tokens: int = 512):
        if type(max_tokens) is not int or max_tokens < 1:
            raise ValueError("max_tokens must be a positive integer")
        self.roots = tuple(Path(p).resolve() for p in roots)
        self.max_tokens = max_tokens
        self.tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = RLock()

    def register(self, path):
        from aletheia_nexus.content.gate import sha256_file

        supplied = Path(path)
        for part in (supplied, *supplied.parents):
            try:
                if _is_reparse_point(part):
                    raise ValueError("Symbolic links cannot be served")
            except FileNotFoundError:
                if part.is_symlink():
                    raise ValueError("Symbolic links cannot be served") from None
        target = supplied.resolve(strict=True)
        if not target.is_file() or not any(
            target.is_relative_to(p) for p in self.roots
        ):
            raise ValueError("File is outside the current workbench")
        # Authorization grants never become downloadable, even if the output
        # workspace itself was selected as a read root.
        if any(part in {".authorizations", ".env"} for part in target.parts):
            raise ValueError("Private credentials cannot be served")
        st = target.stat()
        token = secrets.token_urlsafe(32)
        entry = {
            "path": target,
            "sha256": sha256_file(target),
            "st_mtime_ns": st.st_mtime_ns,
            "st_size": st.st_size,
            "page_count": None,
        }
        with self._lock:
            self.tokens[token] = entry
            self.tokens.move_to_end(token)
            while len(self.tokens) > self.max_tokens:
                self.tokens.popitem(last=False)
        return "/an-file/" + token

    def resolve_with_meta(self, token) -> dict[str, Any]:
        from aletheia_nexus.content.gate import sha256_file

        with self._lock:
            stored = self.tokens.get(token)
            if stored is None:
                raise KeyError("Unknown file")
            self.tokens.move_to_end(token)
            path = stored["path"]
            expected = stored["sha256"]
            cached_mtime = stored["st_mtime_ns"]
            cached_size = stored["st_size"]
            cached_pages = stored["page_count"]

        for part in (path, *path.parents):
            try:
                if _is_reparse_point(part):
                    raise ValueError("Selected path became a symbolic link")
            except FileNotFoundError:
                if part != path:
                    raise
        target = path.resolve(strict=True)
        if target != path or not any(target.is_relative_to(p) for p in self.roots):
            raise ValueError("Selected file changed location")
        st = target.stat()
        if (st.st_mtime_ns, st.st_size) != (cached_mtime, cached_size):
            if sha256_file(target) != expected:
                raise ValueError("Selected file bytes changed")
            with self._lock:
                if self.tokens.get(token) is stored:
                    stored["st_mtime_ns"] = st.st_mtime_ns
                    stored["st_size"] = st.st_size
                    stored["page_count"] = None
                cached_pages = None
        return {
            "path": target,
            "sha256": expected,
            "st_mtime_ns": st.st_mtime_ns,
            "st_size": st.st_size,
            "page_count": cached_pages,
        }

    def resolve(self, token):
        return self.resolve_with_meta(token)["path"]

    def pdf_page_count(self, token) -> int:
        meta = self.resolve_with_meta(token)
        if meta["page_count"] is not None:
            return int(meta["page_count"])
        from pypdf import PdfReader

        count = len(PdfReader(meta["path"]).pages)
        with self._lock:
            stored = self.tokens.get(token)
            if (
                stored is not None
                and stored["st_mtime_ns"] == meta["st_mtime_ns"]
                and stored["st_size"] == meta["st_size"]
            ):
                stored["page_count"] = count
        return count


def split_tags(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(dict.fromkeys(tag for item in value for tag in split_tags(item)))
    if not isinstance(value, str):
        raise ValueError("标签须为文字或文字列表")
    return list(
        dict.fromkeys(
            t.strip() for t in value.replace("，", ",").split(",") if t.strip()
        )
    )


def _is_reparse_point(path):
    # st_file_attributes also covers Windows junctions on Python 3.11, which
    # does not yet provide Path.is_junction(). Never resolve such a directory.
    return path.is_symlink() or bool(
        getattr(path.lstat(), "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


is_reparse_point = _is_reparse_point


def _relative(value):
    if value is None or value == "":
        return ""
    return normalize_folder(value)


def resolve_library_folder(library, relative, *, must_exist=True, reparse_check=None):
    """Return a checked Path and existence; this never creates a directory."""
    check_reparse = reparse_check or _is_reparse_point
    relative = _relative(relative)
    parts = relative.split("/") if relative else []
    if any(part.casefold() in _INTERNAL or part.startswith(".") for part in parts):
        raise ValueError("请选择文献分类目录，不能使用 SI、json 或内部目录。")
    root = Path(library.root)
    candidate = root.joinpath(*parts)
    for part in (candidate, *candidate.parents):
        try:
            if check_reparse(part):
                raise ValueError("分类目录不能经过符号链接或 Windows 目录联接。")
        except FileNotFoundError:
            pass
        if part == root:
            break
    target = Path(library.path(candidate))
    if not target.is_relative_to(root):
        raise ValueError("分类目录必须位于当前文库根目录内。")
    state = Path(getattr(library, "state_dir", root / ".an-workbench")).resolve()
    if state != root and target.is_relative_to(state):
        raise ValueError("不能将工作台内部数据目录用作文献分类。")
    exists = target.exists()
    if exists and not target.is_dir():
        raise ValueError("此路径是已有文件，不能用作分类目录。")
    if must_exist and not exists:
        raise ValueError("所选分类目录尚不存在，请选择已有目录或明确新建子目录。")
    return {"relative": relative, "path": target, "exists": exists}


def create_library_subfolder(library, parent, name, *, reparse_check=None):
    """Create exactly one child only after explicit user action; never overwrite."""
    checked_parent = resolve_library_folder(
        library, parent, reparse_check=reparse_check
    )
    child = normalize_folder(name)
    if child is None or "/" in child:
        raise ValueError("子目录名称请填写一级名称；多层分类可逐级创建。")
    relative = "/".join(filter(None, (checked_parent["relative"], child)))
    target = resolve_library_folder(
        library, relative, must_exist=False, reparse_check=reparse_check
    )
    if target["exists"]:
        raise ValueError("该子目录已经存在，请直接选择已有目录。")
    # Revalidate the parent immediately before mkdir. Parents are not created
    # implicitly, and an existing file or directory always raises instead.
    resolve_library_folder(
        library, checked_parent["relative"], reparse_check=reparse_check
    )
    target["path"].mkdir(exist_ok=False)
    return {
        **resolve_library_folder(library, relative, reparse_check=reparse_check),
        "created": True,
    }


def scan_library_folders(
    library,
    *,
    max_directories=1000,
    max_depth=24,
    max_entries=20000,
    reparse_check=None,
):
    """List directory metadata only, including empty categories, with hard bounds."""
    check_reparse = reparse_check or _is_reparse_point
    for value, ceiling in (
        (max_directories, 10000),
        (max_depth, 64),
        (max_entries, 100000),
    ):
        if type(value) is not int or not 1 <= value <= ceiling:
            raise ValueError("目录扫描上限必须是允许范围内的正整数。")
    root = resolve_library_folder(library, "", reparse_check=check_reparse)["path"]
    root_node = {
        "id": "dir:",
        "label": "文库根目录",
        "icon": "folder_special",
        "relative": "",
        "children": [],
    }
    report = {
        "root": str(root),
        "nodes": [root_node],
        "items": [{"relative": "", "path": str(root)}],
        "count": 1,
        "entries_examined": 0,
        "truncated": False,
        "warnings": [],
        "skipped": {"links": 0, "internal_or_invalid": 0, "unreadable": 0},
        "limits": {
            "directories": max_directories,
            "depth": max_depth,
            "entries": max_entries,
        },
    }
    pending = deque([(root, root_node, 0)])

    def warning(message):
        if message not in report["warnings"] and len(report["warnings"]) < 20:
            report["warnings"].append(message)

    stopped = False
    while pending and not stopped:
        directory, parent_node, depth = pending.popleft()
        if depth >= max_depth:
            report["truncated"] = True
            warning(
                f"已达到目录深度上限 {max_depth}，更深层尚未检查；可手填已有相对路径。"
            )
            continue
        try:
            # Refuse a directory replaced by a junction after initial discovery.
            resolve_library_folder(
                library, parent_node["relative"], reparse_check=check_reparse
            )
            with os.scandir(directory) as entries:
                for entry in entries:
                    if report["entries_examined"] >= max_entries:
                        report["truncated"] = stopped = True
                        warning(
                            f"已达到目录项检查上限 {max_entries}；列表不是完整文库，可手填已有相对路径。"
                        )
                        break
                    report["entries_examined"] += 1
                    path = Path(entry.path)
                    try:
                        if check_reparse(path):
                            report["skipped"]["links"] += 1
                            continue
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        relative = path.relative_to(root).as_posix()
                        try:
                            checked = resolve_library_folder(
                                library, relative, reparse_check=check_reparse
                            )
                        except ValueError:
                            report["skipped"]["internal_or_invalid"] += 1
                            continue
                        if report["count"] >= max_directories:
                            report["truncated"] = stopped = True
                            warning(
                                f"已达到目录数量上限 {max_directories}；列表不是完整文库，可手填已有相对路径。"
                            )
                            break
                        node = {
                            "id": "dir:" + relative,
                            "label": entry.name,
                            "icon": "folder",
                            "relative": relative,
                            "children": [],
                        }
                        parent_node["children"].append(node)
                        report["items"].append(
                            {"relative": relative, "path": str(checked["path"])}
                        )
                        report["count"] += 1
                        pending.append((checked["path"], node, depth + 1))
                    except OSError:
                        report["skipped"]["unreadable"] += 1
        except (OSError, ValueError):
            report["skipped"]["unreadable"] += 1
            warning("部分目录无法读取或已发生变化；未确认的目录不会被当作可用分类。")

    def sort_nodes(node):
        node["children"].sort(key=lambda child: child["label"].casefold())
        for child in node["children"]:
            sort_nodes(child)

    sort_nodes(root_node)
    return report


def _windows_drives():
    """Read the OS drive inventory without probing every possible drive path."""
    listdrives = getattr(os, "listdrives", None)
    if listdrives is not None:
        return list(listdrives())
    import ctypes

    get_drives = ctypes.windll.kernel32.GetLogicalDrives
    get_drives.restype = ctypes.c_uint32
    get_drives.argtypes = []
    mask = get_drives()
    return [f"{chr(65 + index)}:\\" for index in range(26) if mask & (1 << index)]


def import_folder_locations():
    """List shortcut names only; no stat, scan, cookie or file-content reads."""
    home = Path.home()
    places = [
        {"label": "用户主目录", "path": str(home)},
        {"label": "下载文件夹", "path": str(home / "Downloads")},
        {"label": "文档文件夹", "path": str(home / "Documents")},
        {"label": "桌面", "path": str(home / "Desktop")},
    ]
    if os.name == "nt":
        try:
            places.extend(
                {"label": f"磁盘 {drive.rstrip(chr(92))}", "path": drive}
                for drive in _windows_drives()
            )
        except (OSError, AttributeError):
            # The home path is still a usable entry if OS inventory is unavailable.
            pass
    else:
        places.append({"label": "文件系统根目录", "path": "/"})
    return list({item["path"]: item for item in places}.values())


def _existing_import_path(value, *, reparse_check=None):
    check_reparse = reparse_check or _is_reparse_point
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("请选择一个已有的来源文件夹。")
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    if not text:
        raise ValueError("请选择一个已有的来源文件夹。")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError("来源位置需要本机绝对路径，请使用常用位置或磁盘按钮选择。")
    try:
        for part in (path, *path.parents):
            if check_reparse(part):
                raise ValueError("来源文件夹不能经过符号链接或 Windows 目录联接。")
        return path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError("来源文件夹已不存在，请返回上级或选择其他位置。") from exc
    except PermissionError as exc:
        raise ValueError("没有读取这个文件夹的权限，请选择可访问的位置。") from exc
    except OSError as exc:
        raise ValueError(
            "暂时无法访问这个文件夹，请检查磁盘或网络位置后重试。"
        ) from exc


def resolve_import_folder(value, *, reparse_check=None):
    """Check an existing real directory; never create or traverse linked paths."""
    path = _existing_import_path(value, reparse_check=reparse_check)
    if not path.is_dir():
        raise ValueError("所选位置不是文件夹，请选择一个已有目录。")
    return path


def initial_import_folder(initial="", *, reparse_check=None):
    """Use a valid initial directory; unavailable initial paths fall back visibly."""
    warning = ""
    if initial:
        try:
            path = _existing_import_path(initial, reparse_check=reparse_check)
            if path.is_file():
                path = path.parent
            return {
                "path": str(resolve_import_folder(path, reparse_check=reparse_check)),
                "warning": warning,
            }
        except ValueError:
            warning = "原来源位置不可用，已改为显示用户主目录或本机根目录。"
    for candidate in (Path.home(), Path(Path.home().anchor)):
        try:
            return {
                "path": str(
                    resolve_import_folder(candidate, reparse_check=reparse_check)
                ),
                "warning": warning,
            }
        except ValueError:
            continue
    raise ValueError("无法打开默认位置，请检查本机文件夹访问权限。")


def list_import_folders(
    value, *, offset=0, limit=200, max_entries=4000, reparse_check=None
):
    """Read one directory segment, without recursion or opening any files.

    offset counts directory entries, including files. A bounded segment with no
    folders can still have a next segment; this avoids unbounded scanning when a
    source contains many thousands of files. Reparse points are never entered.
    """
    check_reparse = reparse_check or _is_reparse_point
    if type(offset) is not int or offset < 0:
        raise ValueError("文件夹分页位置必须是非负整数。")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("每页文件夹数量必须是 1 到 200 之间的整数。")
    if type(max_entries) is not int or not 1 <= max_entries <= 10000:
        raise ValueError("单次目录项检查数量必须是 1 到 10000 之间的整数。")
    path = resolve_import_folder(value, reparse_check=check_reparse)
    items, examined, skipped = [], 0, 0
    next_offset = None
    try:
        with os.scandir(path) as entries:
            for index, entry in enumerate(entries):
                if index < offset:
                    continue
                if len(items) >= limit or examined >= max_entries:
                    next_offset = index
                    break
                examined += 1
                try:
                    if entry.is_symlink():
                        skipped += 1
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    candidate = Path(entry.path)
                    if check_reparse(candidate):
                        skipped += 1
                        continue
                    items.append({"name": entry.name, "path": str(candidate)})
                except OSError:
                    skipped += 1
    except PermissionError as exc:
        raise ValueError(
            "没有读取这个文件夹的权限，请返回上级或选择其他位置。"
        ) from exc
    except FileNotFoundError as exc:
        raise ValueError("来源文件夹已消失，请返回上级或重新选择。") from exc
    except OSError as exc:
        raise ValueError(
            "无法列出这个文件夹，请检查磁盘、网络位置或访问权限。"
        ) from exc
    items.sort(key=lambda item: item["name"].casefold())
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else None,
        "items": items,
        "offset": offset,
        "next_offset": next_offset,
        "has_more": next_offset is not None,
        "examined": examined,
        "skipped": skipped,
    }
