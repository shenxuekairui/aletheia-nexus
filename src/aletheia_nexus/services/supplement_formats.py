"""Resolve extensionless downloads from a bounded file, never trust HTML as SI."""

import re
from email.message import Message
from pathlib import Path
from zipfile import BadZipFile, ZipFile

MIME_SUFFIXES = {
    "application/pdf": ".pdf",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "image/tiff": ".tiff",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
    "text/plain": ".txt",
    "text/rtf": ".rtf",
    "application/rtf": ".rtf",
    "application/json": ".json",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "image/gif": ".gif",
    "application/gzip": ".gz",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    "video/mpeg": ".mpg",
    "application/vnd.rar": ".rar",
    "application/x-rar-compressed": ".rar",
    "text/x-python": ".py",
}


def reject_reference_only_archive(path):
    """Reject a small ZIP containing only HTML routing notes, never scientific files.

    Inspect bounded text without extraction or following its links. A real file,
    substantive text, or uncertain content keeps the ordinary archive gate.
    """
    from aletheia_nexus.acquire.fulltext.resolution.parser import parse_html

    with ZipFile(path) as archive:
        members = [i for i in archive.infolist() if not i.is_dir()]
        if not 1 <= len(members) <= 8 or any(i.flag_bits & 1 for i in members):
            return
        if sum(i.file_size for i in members) > 64 * 1024:
            return
        for member in members:
            if Path(member.filename).suffix.lower() not in {
                ".html",
                ".htm",
                ".suppl",
                ".txt",
                ".url",
            }:
                return
            try:
                body = archive.read(member).decode("utf-8")
            except (UnicodeError, BadZipFile):
                return
            parsed = parse_html(body)
            text = parsed.visible_text.strip()
            if not (
                len(text) < 500
                and len(text.split()) <= 40
                and any(
                    link.url.startswith(("http://", "https://"))
                    for link in parsed.links
                )
                and re.search(
                    r"\b(?:supplement(?:al|ary)?|supporting)\s+(?:material|information|data)\b",
                    text,
                    re.I,
                )
                and re.search(
                    r"\b(?:hosted|available|located)\s+(?:below|at|on|via|by)\b",
                    text,
                    re.I,
                )
            ):
                return
    raise ValueError("attachment_archive_contains_only_external_references")


def response_filename_suffix(value):
    """Keep only a type hint, never a remote path or token-bearing filename."""
    if not value or len(value) > 2048:
        return ""
    message = Message()
    message["content-disposition"] = value
    try:
        filename = message.get_filename()
    except (LookupError, ValueError, TypeError):
        return ""
    return Path(filename).suffix.lower() if isinstance(filename, str) else ""


def resolve_extension(path, declared, content_type=None):
    """Prefer strong content signatures; retain declarations without strong evidence.

    An invalid OOXML file must not be downgraded into an accepted generic ZIP.
    Pure filename/MIME guesses never override a declared format.
    """
    path = Path(path)
    with path.open("rb") as handle:
        prefix = handle.read(1024)
    if b"%PDF-" in prefix:
        return ".pdf"
    if prefix.startswith(b"PK\x03\x04"):
        try:
            with ZipFile(path) as archive:
                names = set(archive.namelist())
                for member, suffix in (
                    ("xl/workbook.xml", ".xlsx"),
                    ("word/document.xml", ".docx"),
                    ("ppt/presentation.xml", ".pptx"),
                ):
                    if member in names and "[Content_Types].xml" in names:
                        return suffix
                if {"mimetype", "content.xml"} <= names:
                    member = archive.getinfo("mimetype")
                    if member.file_size <= 256:
                        mime = (
                            archive.read(member)
                            .decode("ascii", errors="replace")
                            .strip()
                        )
                        if mime in MIME_SUFFIXES:
                            return MIME_SUFFIXES[mime]
        except BadZipFile:
            pass
        return declared or ".zip"
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if prefix.startswith(b"\xff\xd8\xff"):
        return declared if declared in {".jpg", ".jpeg"} else ".jpg"
    if prefix.startswith((b"II*\x00", b"MM\x00*")):
        return declared if declared in {".tif", ".tiff"} else ".tiff"
    if prefix.startswith(b"{\\rtf"):
        return ".rtf"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if prefix.startswith(b"\x1f\x8b"):
        return ".gz"
    if prefix.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return ".rar"
    if prefix.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return declared if declared in {".mpg", ".mpeg"} else ".mpg"
    if declared:
        return declared
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in MIME_SUFFIXES:
        return MIME_SUFFIXES[mime]
    raise ValueError("attachment_type_not_confirmed")

__all__ = [
    "MIME_SUFFIXES",
    "reject_reference_only_archive",
    "response_filename_suffix",
    "resolve_extension",
]
