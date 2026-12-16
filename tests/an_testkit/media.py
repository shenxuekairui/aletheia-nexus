"""Structural ISO BMFF fixtures. These are not encoded video frames."""

import struct


def bmff_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def mp4_bytes(*, brand: bytes = b"isom", mdat_padding: int = 8) -> bytes:
    ftyp = bmff_box(b"ftyp", brand + struct.pack(">I", 512) + brand)
    mdat = bmff_box(b"mdat", b"\x00" * mdat_padding)
    track = bmff_box(b"tkhd", bytes(84)) + bmff_box(
        b"mdia", bmff_box(b"mdhd", bytes(24))
    )
    moov = bmff_box(b"moov", bmff_box(b"mvhd", bytes(100)) + bmff_box(b"trak", track))
    return ftyp + mdat + moov
