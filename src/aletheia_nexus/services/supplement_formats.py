"""Resolve extensionless downloads from a bounded file, never trust HTML as SI."""

import re
import struct
import zlib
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
    "video/quicktime": ".mov",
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


def _is_printable_fourcc(value: bytes) -> bool:
    return len(value) == 4 and all(0x20 <= b <= 0x7E for b in value)


def _read_bmff_box_header(
    handle, offset: int, file_size: int
) -> tuple[int, bytes, int]:
    if offset + 8 > file_size:
        raise ValueError("invalid_media_attachment")
    handle.seek(offset)
    header = handle.read(8)
    if len(header) < 8:
        raise ValueError("invalid_media_attachment")
    size = int.from_bytes(header[:4], "big")
    box_type = header[4:8]
    if not _is_printable_fourcc(box_type):
        raise ValueError("invalid_media_attachment")
    if size == 1:
        if offset + 16 > file_size:
            raise ValueError("invalid_media_attachment")
        ext = handle.read(8)
        if len(ext) < 8:
            raise ValueError("invalid_media_attachment")
        box_size = int.from_bytes(ext, "big")
        header_len = 16
    elif size == 0:
        box_size = file_size - offset
        header_len = 8
    else:
        box_size = size
        header_len = 8
    if box_size < header_len or offset + box_size > file_size:
        raise ValueError("invalid_media_attachment")
    return box_size, box_type, header_len


def _detect_isobmff_ftyp(path: Path) -> bytes | None:
    file_size = path.stat().st_size
    if file_size < 12:
        return None
    offset = 0
    with path.open("rb") as handle:
        for _ in range(16):
            if offset >= 64 or offset >= file_size:
                return None
            try:
                box_size, box_type, header_len = _read_bmff_box_header(
                    handle, offset, file_size
                )
            except ValueError:
                return None
            if box_type == b"ftyp":
                if box_size < header_len + 4:
                    return None
                handle.seek(offset + header_len)
                brand = handle.read(4)
                if not _is_printable_fourcc(brand) or brand == b"    ":
                    return None
                return brand
            if box_size == file_size - offset:
                return None
            offset += box_size
    return None


def _bmff_boxes(handle, offset: int, end: int, budget: list[int]):
    """Walk bounded box ranges without loading large media payloads."""
    while offset < end:
        if budget[0] <= 0:
            raise ValueError("invalid_media_attachment")
        budget[0] -= 1
        length, kind, header = _read_bmff_box_header(handle, offset, end)
        yield kind, offset, offset + header, offset + length
        offset += length


def validate_isobmff_container(path: Path) -> None:
    """Check a self-contained MP4/MOV structure, not codec decodability."""
    path = Path(path)
    has_ftyp = has_movie = has_data = False
    # Bound work across levels, not the file size. Fragmented files may have
    # multiple mdat boxes, and the movie metadata can come last.
    budget = [65_536]
    with path.open("rb") as handle:
        for kind, offset, start, end in _bmff_boxes(
            handle, 0, path.stat().st_size, budget
        ):
            if kind == b"ftyp":
                size = end - start
                if has_ftyp or offset >= 64 or size < 8 or size % 4:
                    raise ValueError("invalid_media_attachment")
                handle.seek(start)
                brand = handle.read(4)
                if not _is_printable_fourcc(brand) or brand == b"    ":
                    raise ValueError("invalid_media_attachment")
                has_ftyp = True
            elif kind == b"mdat":
                has_data |= end > start
            elif kind == b"moov":
                header = track = False
                for child, _, content, limit in _bmff_boxes(handle, start, end, budget):
                    if child == b"mvhd":
                        header = limit - content >= 100
                    elif child == b"trak":
                        fields = {
                            tag
                            for tag, _, pos, stop in _bmff_boxes(
                                handle, content, limit, budget
                            )
                            if stop > pos
                        }
                        track |= {b"tkhd", b"mdia"} <= fields
                if not header or not track:
                    raise ValueError("invalid_media_attachment")
                has_movie = True
    if not (has_ftyp and has_movie and has_data):
        raise ValueError("invalid_media_attachment")


def _read_rar5_vint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift_index in range(10):
        pos = offset + shift_index
        if pos >= len(data):
            raise ValueError("invalid_compressed_attachment")
        byte = data[pos]
        value |= (byte & 0x7F) << (7 * shift_index)
        if not (byte & 0x80):
            return value, pos + 1
    raise ValueError("invalid_compressed_attachment")


def validate_rar_archive(path: Path) -> dict[str, object]:
    """Validate RAR4/RAR5 signature, block header structure, and header CRCs."""
    path = Path(path)
    file_size = path.stat().st_size
    with path.open("rb") as handle:
        sig = handle.read(8)
        if sig == b"Rar!\x1a\x07\x01\x00":
            offset = 8
            blocks = 0
            while offset < file_size:
                blocks += 1
                if blocks > 4096 or offset + 6 > file_size:
                    raise ValueError("invalid_compressed_attachment")
                handle.seek(offset)
                head_prefix = handle.read(14)
                if len(head_prefix) < 6:
                    raise ValueError("invalid_compressed_attachment")
                head_crc = int.from_bytes(head_prefix[:4], "little")
                head_size, body_rel = _read_rar5_vint(head_prefix, 4)
                vint_len = body_rel - 4
                if head_size < 2 or head_size > 2 * 1024 * 1024:
                    raise ValueError("invalid_compressed_attachment")
                body_offset = offset + 4 + vint_len
                if body_offset + head_size > file_size:
                    raise ValueError("invalid_compressed_attachment")
                handle.seek(offset + 4)
                crc_region = handle.read(vint_len + head_size)
                if len(crc_region) != vint_len + head_size:
                    raise ValueError("invalid_compressed_attachment")
                if (zlib.crc32(crc_region) & 0xFFFFFFFF) != head_crc:
                    raise ValueError("invalid_compressed_attachment")
                body = crc_region[vint_len:]
                head_type, cursor = _read_rar5_vint(body, 0)
                head_flags, cursor = _read_rar5_vint(body, cursor)
                if blocks == 1:
                    if head_type not in {1, 4}:
                        raise ValueError("invalid_compressed_attachment")
                elif head_type not in {1, 2, 3, 4, 5}:
                    raise ValueError("invalid_compressed_attachment")
                if head_flags & 0x0001:
                    extra_size, cursor = _read_rar5_vint(body, cursor)
                    if extra_size > len(body) - cursor:
                        raise ValueError("invalid_compressed_attachment")
                data_size = 0
                if head_flags & 0x0002:
                    data_size, cursor = _read_rar5_vint(body, cursor)
                next_offset = body_offset + head_size + data_size
                if next_offset > file_size:
                    raise ValueError("invalid_compressed_attachment")
                offset = next_offset
                if head_type == 5:
                    break
            if blocks < 1:
                raise ValueError("invalid_compressed_attachment")
            return {"version": 5, "integrity_depth": "header_verified_only"}

        if sig[:7] == b"Rar!\x1a\x07\x00":
            offset = 7
            if offset + 13 > file_size:
                raise ValueError("invalid_compressed_attachment")
            handle.seek(offset)
            base = handle.read(7)
            if len(base) < 7:
                raise ValueError("invalid_compressed_attachment")
            head_crc, head_type, head_flags, head_size = struct.unpack("<HBHH", base)
            if head_type != 0x73 or head_size < 13 or offset + head_size > file_size:
                raise ValueError("invalid_compressed_attachment")
            handle.seek(offset)
            main_header = handle.read(head_size)
            if len(main_header) != head_size:
                raise ValueError("invalid_compressed_attachment")
            if (zlib.crc32(main_header[2:head_size]) & 0xFFFF) != head_crc:
                raise ValueError("invalid_compressed_attachment")
            offset += head_size
            if (head_flags & 0x8000) and head_size >= 11:
                add_size = int.from_bytes(main_header[7:11], "little")
                if offset + add_size > file_size:
                    raise ValueError("invalid_compressed_attachment")
                offset += add_size
            sub_blocks = 0
            while offset < file_size:
                sub_blocks += 1
                if sub_blocks > 4096 or offset + 7 > file_size:
                    raise ValueError("invalid_compressed_attachment")
                handle.seek(offset)
                b_base = handle.read(7)
                if len(b_base) < 7:
                    raise ValueError("invalid_compressed_attachment")
                b_crc, b_type, b_flags, b_size = struct.unpack("<HBHH", b_base)
                if (
                    b_size < 7
                    or offset + b_size > file_size
                    or b_type not in {0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B}
                ):
                    raise ValueError("invalid_compressed_attachment")
                handle.seek(offset)
                b_header = handle.read(b_size)
                if len(b_header) != b_size:
                    raise ValueError("invalid_compressed_attachment")
                if (zlib.crc32(b_header[2:b_size]) & 0xFFFF) != b_crc:
                    raise ValueError("invalid_compressed_attachment")
                offset += b_size
                if (b_flags & 0x8000) and b_size >= 11:
                    add_size = int.from_bytes(b_header[7:11], "little")
                    if offset + add_size > file_size:
                        raise ValueError("invalid_compressed_attachment")
                    offset += add_size
                if b_type == 0x7B:
                    break
            if sub_blocks < 1:
                raise ValueError("invalid_compressed_attachment")
            return {"version": 4, "integrity_depth": "header_verified_only"}

    raise ValueError("invalid_compressed_attachment")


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
        try:
            validate_rar_archive(path)
            return ".rar"
        except ValueError:
            if not declared:
                raise ValueError("invalid_compressed_attachment")
    if prefix.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return declared if declared in {".mpg", ".mpeg"} else ".mpg"
    brand = _detect_isobmff_ftyp(path)
    if brand is not None:
        return ".mov" if brand == b"qt  " or declared == ".mov" else ".mp4"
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
    "validate_isobmff_container",
    "validate_rar_archive",
]
