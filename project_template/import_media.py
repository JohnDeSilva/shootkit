#!/usr/bin/env python3
"""Copy videos, Insta360 360° videos, photos, and their associated metadata into a project folder.

Routing layout:
    Regular videos + sidecars  -> <project>/01_source_files/00_video/<MM>/<DD>/
    Insta360 videos + sidecars -> <project>/01_source_files/03_360_video/<MM>/<DD>/
    Photos + sidecars          -> <project>/01_source_files/02_photo/<MM>/<DD>/<FILE_TYPE>/

Run from inside the project folder and pass one or more source folders to search:

    ./import_media.py /path/to/footage
    ./import_media.py --dry-run -v /Volumes/SD_CARD
"""

from __future__ import annotations

import argparse
import errno
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple

VIDEO_EXTENSIONS: Set[str] = {
    ".mp4",
    ".mkv",
    ".mov",
    ".m4v",
    ".avi",
    ".mts",
    ".m2ts",
    ".mxf",
    ".mpg",
    ".mpeg",
    ".webm",
    ".wmv",
    ".flv",
    ".3gp",
    ".r3d",
    ".braw",
    ".insv",
    ".crm",
}

RAW_PHOTO_EXTENSIONS: Set[str] = {
    ".arw",
    ".cr2",
    ".cr3",
    ".crw",
    ".nef",
    ".nrw",
    ".dng",
    ".raf",
    ".orf",
    ".rw2",
    ".pef",
    ".srw",
    ".3fr",
    ".iiq",
    ".gpr",
    ".insp",
    ".srf",
    ".sr2",
    ".erf",
    ".mrw",
    ".x3f",
    ".raw",
}

STANDARD_PHOTO_EXTENSIONS: Set[str] = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".webp",
    ".bmp",
    ".gif",
    ".psd",
    ".avif",
}

PHOTO_EXTENSIONS: Set[str] = RAW_PHOTO_EXTENSIONS | STANDARD_PHOTO_EXTENSIONS

VIDEO_METADATA_EXTENSIONS: Set[str] = {
    ".xml",
    ".lrv",
    ".lrf",
    ".thm",
    ".xmp",
    ".srt",
    ".vtt",
    ".ass",
    ".ssa",
    ".smi",
    ".ppn",
    ".bim",
    ".cpi",
    ".aae",
    ".json",
    ".nfo",
    ".md5",
    ".edl",
    ".ale",
    ".cube",
    ".insprj",
    ".gyro",
}

PHOTO_METADATA_EXTENSIONS: Set[str] = {
    ".xmp",
    ".aae",
    ".xml",
    ".json",
    ".dop",
    ".pp3",
    ".cos",
    ".on1",
}

MP4_EXTENSIONS: Set[str] = {".mp4", ".mov", ".m4v", ".3gp", ".insv"}
MKV_EXTENSIONS: Set[str] = {".mkv", ".webm"}
JPEG_EXTENSIONS: Set[str] = {".jpg", ".jpeg"}
TIFF_EXIF_EXTENSIONS: Set[str] = {
    ".tif",
    ".tiff",
    ".arw",
    ".cr2",
    ".nef",
    ".nrw",
    ".dng",
    ".orf",
    ".rw2",
    ".pef",
    ".srw",
    ".3fr",
    ".iiq",
    ".gpr",
    ".srf",
    ".sr2",
    ".erf",
    ".mrw",
}

# Seconds between 1904-01-01T00:00:00Z (QuickTime/MP4 epoch) and 1970-01-01T00:00:00Z
MAC_EPOCH_OFFSET = 2082844800
MATROSKA_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)

ISO_DATE_RE = re.compile(
    r"(?P<year>\d{4})[-:/](?P<month>\d{2})[-:/](?P<day>\d{2})"
    r"(?:[T ](?P<hour>\d{2}):(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.\d+)?)?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})?)?"
)

GOPRO_STEM_RE = re.compile(r"^G[XH](\d{6})$", re.IGNORECASE)
# Standard Insta360 clip naming: VID_YYYYMMDD_HHMMSS_00_001, PRO_VID_YYYYMMDD_HHMMSS_00_001, etc.
INSTA360_CLIP_RE = re.compile(
    r"^(?P<prefix>PRO_)?VID_(?P<date>\d{8})_(?P<time>\d{6})_(?P<lens>\d{2})_(?P<seq>\d{3,4})(?P<rest>.*)$",
    re.IGNORECASE,
)
INSTA360_PHOTO_RE = re.compile(
    r"^IMG_(?P<date>\d{8})_(?P<time>\d{6})_(?P<lens>\d{2})_(?P<seq>\d{3,4})(?P<rest>.*)$",
    re.IGNORECASE,
)
INSTA360_SIMPLE_VID_RE = re.compile(r"^(?P<prefix>PRO_)?VID_(?P<tail>.+)$", re.IGNORECASE)

# General filename date patterns (checked in order):
# 1. Delimited YYYY-MM-DD, YYYY_MM_DD, YYYY.MM.DD (e.g. 2026-10-23_clip, Screenshot 2026-10-23 at ...)
FILENAME_YMD_DELIM_RE = re.compile(
    r"(?<!\d)(?P<y>(?:199\d|20\d\d))[-_.](?P<m>0[1-9]|1[0-2])[-_.](?P<d>0[1-9]|[12]\d|3[01])(?!\d)"
)
# 2. Compact YYYYMMDD or YYYYMMDDHHMMSS (e.g. VID_20261023_143210, DJI_20261023143210_0001_D, PXL_20261023_143210123)
FILENAME_YMD_COMPACT_RE = re.compile(
    r"(?<!\d)(?P<y>(?:199\d|20\d\d))(?P<m>0[1-9]|1[0-2])(?P<d>0[1-9]|[12]\d|3[01])"
    r"(?=(?:[01]\d|2[0-3])[0-5]\d[0-5]\d(?!\d)|(?!\d))"
)
# 3. Delimited MM-DD-YYYY, MM_DD_YYYY, MM.DD.YYYY (e.g. 10-23-2026_clip)
FILENAME_MDY_DELIM_RE = re.compile(
    r"(?<!\d)(?P<m>0[1-9]|1[0-2])[-_.](?P<d>0[1-9]|[12]\d|3[01])[-_.](?P<y>(?:199\d|20\d\d))(?!\d)"
)

_EXIFTOOL_PATH: Optional[str] = shutil.which("exiftool")
_FFPROBE_PATH: Optional[str] = shutil.which("ffprobe")
_MDLS_PATH: Optional[str] = shutil.which("mdls")
_SIPS_PATH: Optional[str] = shutil.which("sips")


def parse_date_string(value: str, convert_utc_to_local: bool = True) -> Optional[datetime]:
    """Parse common ISO-8601 / EXIF / sips / mdls date strings (Python 3.9 compatible)."""
    if not value:
        return None
    m = ISO_DATE_RE.search(value.strip())
    if not m:
        return None

    year = int(m.group("year"))
    month = int(m.group("month"))
    day = int(m.group("day"))
    if not (1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None

    hour = int(m.group("hour") or 0)
    minute = int(m.group("minute") or 0)
    second = int(m.group("second") or 0)
    tz_str = m.group("tz")

    try:
        if tz_str:
            if tz_str == "Z":
                dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
                return dt.astimezone() if convert_utc_to_local else dt
            sign = 1 if tz_str[0] == "+" else -1
            digits = tz_str[1:].replace(":", "")
            offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])) * sign
            dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone(offset))
            # If the string is explicitly UTC (+0000), convert to local time;
            # if it has a non-UTC camera timezone offset, preserve that shoot date/timezone.
            if offset == timedelta(0) and convert_utc_to_local:
                return dt.astimezone()
            return dt
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def find_video_sidecars(video_path: Path, sibling_photo_stems: Set[str]) -> List[Path]:
    """Find metadata/sidecar files in the same directory associated with video_path."""
    parent = video_path.parent
    stem = video_path.stem
    stem_lower = stem.lower()
    name_lower = video_path.name.lower()

    sony_xml_re = re.compile(r"^" + re.escape(stem) + r"M\d+$", re.IGNORECASE)

    gopro_match = GOPRO_STEM_RE.match(stem)
    gopro_lrv_stem = f"gl{gopro_match.group(1)}".lower() if gopro_match else None

    insta_lrv_stems: Set[str] = set()
    insta_clip_match = INSTA360_CLIP_RE.match(stem)
    if insta_clip_match:
        prefix = (insta_clip_match.group("prefix") or "").lower()
        date_part = insta_clip_match.group("date")
        time_part = insta_clip_match.group("time")
        lens_part = insta_clip_match.group("lens")
        seq_part = insta_clip_match.group("seq")
        rest_part = insta_clip_match.group("rest").lower()
        # Insta360 cameras pair _00_ with _00_/_01_ LRV and _10_ with _10_/_11_ LRV
        candidate_lenses = {lens_part}
        if lens_part == "00":
            candidate_lenses.add("01")
        elif lens_part == "10":
            candidate_lenses.add("11")
        for l_code in candidate_lenses:
            insta_lrv_stems.add(f"{prefix}lrv_{date_part}_{time_part}_{l_code}_{seq_part}{rest_part}")
    else:
        insta_simple_match = INSTA360_SIMPLE_VID_RE.match(stem)
        if insta_simple_match:
            prefix = (insta_simple_match.group("prefix") or "").lower()
            insta_lrv_stems.add(f"{prefix}lrv_{insta_simple_match.group('tail').lower()}")

    associated: List[Path] = []
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return associated

    for candidate in entries:
        if candidate == video_path or not candidate.is_file():
            continue
        if candidate.name.startswith("."):
            continue

        ext_lower = candidate.suffix.lower()
        if ext_lower not in VIDEO_METADATA_EXTENSIONS:
            continue

        cand_stem_lower = candidate.stem.lower()
        cand_name_lower = candidate.name.lower()

        is_match = False
        # 1. Exact stem match (e.g. video1.xml, video1.lrv, DJI_0001.SRT)
        if cand_stem_lower == stem_lower:
            # For iPhone Live Photos (IMG_0042.HEIC + IMG_0042.MOV + IMG_0042.AAE),
            # let the sibling photo claim bare-stem .aae/.xmp edit sidecars.
            if ext_lower in {".aae", ".xmp"} and stem_lower in sibling_photo_stems:
                is_match = False
            else:
                is_match = True
        # 2. Double extension (e.g. video1.mp4.xmp, video1.mp4.xml)
        elif cand_name_lower.startswith(name_lower + "."):
            is_match = True
        # 3. Sony XAVC/Alpha sidecar (e.g. C0001.MP4 -> C0001M01.XML)
        elif ext_lower == ".xml" and sony_xml_re.match(candidate.stem):
            is_match = True
        # 4. GoPro sidecar (e.g. GX010123.MP4 -> GL010123.LRV / GL010123.THM)
        elif gopro_lrv_stem and ext_lower in {".lrv", ".thm"} and cand_stem_lower == gopro_lrv_stem:
            is_match = True
        # 5. Insta360 LRV sidecar (e.g. VID_..._00_001.insv -> LRV_..._01_001.lrv)
        elif insta_lrv_stems and ext_lower == ".lrv" and cand_stem_lower in insta_lrv_stems:
            is_match = True

        if is_match:
            associated.append(candidate)

    return associated


def find_photo_sidecars(photo_path: Path) -> List[Path]:
    """Find metadata/edit sidecar files (XMP, AAE, etc.) in the same directory as photo_path."""
    parent = photo_path.parent
    stem_lower = photo_path.stem.lower()
    name_lower = photo_path.name.lower()

    associated: List[Path] = []
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return associated

    for candidate in entries:
        if candidate == photo_path or not candidate.is_file():
            continue
        if candidate.name.startswith("."):
            continue

        ext_lower = candidate.suffix.lower()
        if ext_lower not in PHOTO_METADATA_EXTENSIONS:
            continue

        cand_stem_lower = candidate.stem.lower()
        cand_name_lower = candidate.name.lower()

        if cand_stem_lower == stem_lower or cand_name_lower.startswith(name_lower + "."):
            associated.append(candidate)

    return associated


def is_insta360_video(video_path: Path, sidecars: Sequence[Path]) -> bool:
    """Return True if video_path is an Insta360 video (e.g. .insv or Insta360 clip naming)."""
    if video_path.suffix.lower() == ".insv":
        return True
    if INSTA360_CLIP_RE.match(video_path.stem):
        return True
    for sidecar in sidecars:
        ext = sidecar.suffix.lower()
        stem_lower = sidecar.stem.lower()
        if ext == ".insprj":
            return True
        if ext == ".lrv" and (stem_lower.startswith("lrv_") or stem_lower.startswith("pro_lrv_")):
            return True
    return False


def extract_date_from_xml(sidecars: Sequence[Path]) -> Optional[Tuple[datetime, str]]:
    """Extract shoot date from associated camera XML or XMP sidecars."""
    priority_tags = {
        "creationdate": 0,
        "datetimeoriginal": 0,
        "datecreated": 1,
        "createdate": 2,
        "recorddate": 3,
        "shootdate": 4,
    }
    best: Optional[Tuple[int, datetime, str]] = None

    for path in sidecars:
        if path.suffix.lower() not in {".xml", ".xmp"}:
            continue
        try:
            tree = ET.parse(path)
            root = tree.getroot()
        except (ET.ParseError, OSError):
            continue

        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1].lower()
            if tag in priority_tags:
                raw = elem.attrib.get("value") or elem.text or ""
                dt = parse_date_string(raw)
                if dt:
                    rank = priority_tags[tag]
                    if best is None or rank < best[0]:
                        best = (rank, dt, f"sidecar:{path.name}")
                        if rank == 0:
                            return dt, f"sidecar:{path.name}"

            # XMP often stores exif:DateTimeOriginal / xmp:CreateDate as attributes on rdf:Description
            for attr_k, attr_v in elem.attrib.items():
                attr_local = attr_k.split("}", 1)[-1].lower()
                if attr_local in priority_tags:
                    dt = parse_date_string(attr_v)
                    if dt:
                        rank = priority_tags[attr_local]
                        if best is None or rank < best[0]:
                            best = (rank, dt, f"sidecar:{path.name}")
                            if rank == 0:
                                return dt, f"sidecar:{path.name}"

    if best:
        return best[1], best[2]
    return None


def _parse_tiff_exif(f, tiff_start: int, file_size: int) -> Optional[datetime]:
    """Parse EXIF DateTimeOriginal / CreateDate / DateTime from a TIFF/RAW header."""
    if tiff_start + 8 > file_size:
        return None
    f.seek(tiff_start)
    header = f.read(8)
    if len(header) < 8:
        return None

    byte_order = header[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return None

    magic, ifd0_offset = struct.unpack(endian + "HI", header[2:8])
    # Standard TIFF (42), Panasonic RW2 (0x0055), Olympus ORF (0x4F52 / 0x5352)
    if magic not in {42, 0x0055, 0x4F52, 0x5352}:
        return None

    def read_ifd(ifd_rel_offset: int) -> Dict[int, Tuple[int, int, bytes]]:
        entries: Dict[int, Tuple[int, int, bytes]] = {}
        pos = tiff_start + ifd_rel_offset
        if pos < tiff_start or pos + 2 > file_size:
            return entries
        f.seek(pos)
        count_bytes = f.read(2)
        if len(count_bytes) < 2:
            return entries
        count = struct.unpack(endian + "H", count_bytes)[0]
        if count > 500:
            return entries
        raw_entries = f.read(count * 12)
        for i in range(0, len(raw_entries) - 11, 12):
            tag, ftype, num_vals = struct.unpack(endian + "HHI", raw_entries[i : i + 8])
            val_bytes = raw_entries[i + 8 : i + 12]
            entries[tag] = (ftype, num_vals, val_bytes)
        return entries

    def read_ascii(entry: Tuple[int, int, bytes]) -> Optional[str]:
        ftype, num_vals, val_bytes = entry
        if ftype != 2 or num_vals == 0 or num_vals > 64:
            return None
        if num_vals <= 4:
            raw = val_bytes[:num_vals]
        else:
            offset = struct.unpack(endian + "I", val_bytes)[0]
            pos = tiff_start + offset
            if pos < tiff_start or pos + num_vals > file_size:
                return None
            f.seek(pos)
            raw = f.read(num_vals)
        return raw.decode("ascii", errors="ignore").strip("\x00 ")

    ifd0 = read_ifd(ifd0_offset)
    if not ifd0:
        return None

    # 1. Follow ExifIFDPointer (0x8769) for DateTimeOriginal (0x9003) or CreateDate (0x9004)
    if 0x8769 in ifd0:
        exif_ifd_offset = struct.unpack(endian + "I", ifd0[0x8769][2])[0]
        exif_ifd = read_ifd(exif_ifd_offset)
        for tag in (0x9003, 0x9004):
            if tag in exif_ifd:
                text = read_ascii(exif_ifd[tag])
                if text:
                    dt = parse_date_string(text, convert_utc_to_local=False)
                    if dt:
                        return dt

    # 2. Fallback to IFD0 DateTime (0x0132)
    if 0x0132 in ifd0:
        text = read_ascii(ifd0[0x0132])
        if text:
            dt = parse_date_string(text, convert_utc_to_local=False)
            if dt:
                return dt

    return None


def extract_date_from_photo_exif(photo_path: Path) -> Optional[Tuple[datetime, str]]:
    """Extract shoot date from JPEG or TIFF-based RAW EXIF headers without external tools."""
    ext = photo_path.suffix.lower()
    try:
        file_size = photo_path.stat().st_size
        with photo_path.open("rb") as f:
            if ext in JPEG_EXTENSIONS:
                if f.read(2) != b"\xff\xd8":
                    return None
                pos = 2
                while pos + 4 <= file_size:
                    f.seek(pos)
                    b = f.read(1)
                    if not b or b != b"\xff":
                        break
                    # Skip fill 0xFF bytes
                    marker = f.read(1)
                    while marker == b"\xff":
                        pos += 1
                        marker = f.read(1)
                    if not marker:
                        break
                    m = marker[0]
                    # SOS (0xDA) or EOI (0xD9) -> end of metadata headers
                    if m in {0xDA, 0xD9}:
                        break
                    # Standalone markers without length
                    if m == 0x01 or (0xD0 <= m <= 0xD8):
                        pos += 2
                        continue
                    len_bytes = f.read(2)
                    if len(len_bytes) < 2:
                        break
                    seg_len = struct.unpack(">H", len_bytes)[0]
                    if seg_len < 2:
                        break
                    payload_start = pos + 4
                    if m == 0xE1 and seg_len >= 16:  # APP1
                        sig = f.read(6)
                        if sig == b"Exif\x00\x00":
                            dt = _parse_tiff_exif(f, payload_start + 6, min(payload_start - 2 + seg_len, file_size))
                            if dt:
                                return dt, "exif:jpeg"
                    pos = payload_start - 2 + seg_len
            elif ext in TIFF_EXIF_EXTENSIONS:
                dt = _parse_tiff_exif(f, 0, file_size)
                if dt:
                    return dt, "exif:tiff"
    except OSError:
        return None
    return None


def _iter_mp4_boxes(f, start: int, end: int):
    """Yield (box_type, payload_start, box_end) for ISO BMFF / QuickTime boxes."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos

        if size < header_size:
            break
        box_end = min(pos + size, end)
        yield box_type, pos + header_size, box_end
        if box_end <= pos:
            break
        pos = box_end


def _parse_qt_data_box_text(f, start: int, end: int) -> Optional[str]:
    """Read UTF-8 text from an ilst item containing a 'data' child box."""
    for box_type, p_start, p_end in _iter_mp4_boxes(f, start, end):
        if box_type == b"data" and p_end - p_start > 8:
            f.seek(p_start + 8)
            raw = f.read(min(p_end - p_start - 8, 256))
            return raw.decode("utf-8", errors="ignore").strip("\x00 ")
    return None


def _parse_qt_meta_creationdate(f, meta_start: int, meta_end: int) -> Optional[datetime]:
    """Parse com.apple.quicktime.creationdate or ©day from a QuickTime/MP4 meta box."""
    if meta_end - meta_start < 12:
        return None

    f.seek(meta_start)
    peek = f.read(8)
    child_start = meta_start if peek[4:8] in {b"hdlr", b"keys", b"ilst"} else meta_start + 4

    keys_map: Dict[int, str] = {}
    ilst_range: Optional[Tuple[int, int]] = None

    for box_type, p_start, p_end in _iter_mp4_boxes(f, child_start, meta_end):
        if box_type == b"keys" and p_end - p_start >= 8:
            f.seek(p_start + 4)
            entry_count = struct.unpack(">I", f.read(4))[0]
            k_pos = p_start + 8
            for idx in range(1, min(entry_count, 1000) + 1):
                if k_pos + 8 > p_end:
                    break
                f.seek(k_pos)
                k_size = struct.unpack(">I", f.read(4))[0]
                if k_size < 8 or k_pos + k_size > p_end:
                    break
                f.seek(k_pos + 8)
                key_name = f.read(k_size - 8).decode("utf-8", errors="ignore")
                keys_map[idx] = key_name
                k_pos += k_size
        elif box_type == b"ilst":
            ilst_range = (p_start, p_end)

    if not ilst_range:
        return None

    day_dt: Optional[datetime] = None
    for box_type, p_start, p_end in _iter_mp4_boxes(f, ilst_range[0], ilst_range[1]):
        if box_type == b"\xa9day":
            text = _parse_qt_data_box_text(f, p_start, p_end)
            if text:
                dt = parse_date_string(text)
                if dt:
                    day_dt = dt
        else:
            key_idx = struct.unpack(">I", box_type)[0]
            key_name = keys_map.get(key_idx, "")
            if key_name == "com.apple.quicktime.creationdate":
                text = _parse_qt_data_box_text(f, p_start, p_end)
                if text:
                    dt = parse_date_string(text)
                    if dt:
                        return dt

    return day_dt


def extract_date_from_mp4(video_path: Path) -> Optional[Tuple[datetime, str]]:
    """Extract shoot date from MP4/MOV/M4V/INSV container metadata without external tools."""
    try:
        file_size = video_path.stat().st_size
        with video_path.open("rb") as f:
            moov_range: Optional[Tuple[int, int]] = None
            for box_type, p_start, p_end in _iter_mp4_boxes(f, 0, file_size):
                if box_type == b"moov":
                    moov_range = (p_start, p_end)
                    break

            if not moov_range:
                return None

            mvhd_dt: Optional[datetime] = None
            udta_dt: Optional[datetime] = None

            for box_type, p_start, p_end in _iter_mp4_boxes(f, moov_range[0], moov_range[1]):
                if box_type == b"meta":
                    dt = _parse_qt_meta_creationdate(f, p_start, p_end)
                    if dt:
                        return dt, "mp4:meta"
                elif box_type == b"udta":
                    for u_type, u_start, u_end in _iter_mp4_boxes(f, p_start, p_end):
                        if u_type == b"meta":
                            dt = _parse_qt_meta_creationdate(f, u_start, u_end)
                            if dt:
                                udta_dt = dt
                        elif u_type == b"\xa9day" and u_end - u_start >= 4:
                            f.seek(u_start)
                            str_len = struct.unpack(">H", f.read(2))[0]
                            f.seek(u_start + 4)
                            raw = f.read(min(str_len, u_end - u_start - 4, 256))
                            dt = parse_date_string(raw.decode("utf-8", errors="ignore"))
                            if dt:
                                udta_dt = dt
                elif box_type == b"mvhd" and p_end - p_start >= 12:
                    f.seek(p_start)
                    version = f.read(1)[0]
                    f.seek(p_start + 4)
                    if version == 0:
                        creation_time = struct.unpack(">I", f.read(4))[0]
                    elif version == 1 and p_end - p_start >= 20:
                        creation_time = struct.unpack(">Q", f.read(8))[0]
                    else:
                        creation_time = 0

                    if creation_time > MAC_EPOCH_OFFSET:
                        unix_ts = creation_time - MAC_EPOCH_OFFSET
                        try:
                            candidate = datetime.fromtimestamp(unix_ts, tz=timezone.utc).astimezone()
                            if 1990 <= candidate.year <= 2100:
                                mvhd_dt = candidate
                        except (OSError, OverflowError, ValueError):
                            pass

            if udta_dt:
                return udta_dt, "mp4:udta"
            if mvhd_dt:
                return mvhd_dt, "mp4:mvhd"
    except OSError:
        return None
    return None


def _read_ebml_vint(f, keep_marker: bool) -> Optional[Tuple[int, int, bool]]:
    """Read an EBML variable-length integer. Returns (value, byte_length, is_unknown)."""
    first_byte = f.read(1)
    if not first_byte:
        return None
    b0 = first_byte[0]
    if b0 == 0:
        return None

    length = 1
    mask = 0x80
    while not (b0 & mask):
        mask >>= 1
        length += 1
        if length > 8:
            return None

    rest = f.read(length - 1)
    if len(rest) < length - 1:
        return None

    val = b0 if keep_marker else (b0 & (mask - 1))
    for b in rest:
        val = (val << 8) | b

    all_ones = (1 << (7 * length)) - 1
    is_unknown = (not keep_marker) and (val == all_ones)
    return val, length, is_unknown


def extract_date_from_mkv(video_path: Path) -> Optional[Tuple[datetime, str]]:
    """Extract DateUTC from MKV/WebM Matroska Segment -> Info without external tools."""
    try:
        file_size = video_path.stat().st_size
        with video_path.open("rb") as f:
            pos = 0
            seg_start = None
            seg_end = file_size

            while pos < file_size:
                f.seek(pos)
                eid_res = _read_ebml_vint(f, keep_marker=True)
                if not eid_res:
                    break
                eid, eid_len, _ = eid_res
                size_res = _read_ebml_vint(f, keep_marker=False)
                if not size_res:
                    break
                esize, size_len, is_unknown = size_res
                payload_start = pos + eid_len + size_len
                if eid == 0x18538067:
                    seg_start = payload_start
                    seg_end = file_size if is_unknown else min(payload_start + esize, file_size)
                    break
                if is_unknown:
                    break
                pos = payload_start + esize

            if seg_start is None:
                return None

            pos = seg_start
            steps = 0
            while pos < seg_end and steps < 500:
                steps += 1
                f.seek(pos)
                eid_res = _read_ebml_vint(f, keep_marker=True)
                if not eid_res:
                    break
                eid, eid_len, _ = eid_res
                size_res = _read_ebml_vint(f, keep_marker=False)
                if not size_res:
                    break
                esize, size_len, is_unknown = size_res
                payload_start = pos + eid_len + size_len
                elem_end = seg_end if is_unknown else min(payload_start + esize, seg_end)

                if eid == 0x1549A966:  # Info
                    ipos = payload_start
                    while ipos < elem_end:
                        f.seek(ipos)
                        ieid_res = _read_ebml_vint(f, keep_marker=True)
                        if not ieid_res:
                            break
                        ieid, ieid_len, _ = ieid_res
                        isize_res = _read_ebml_vint(f, keep_marker=False)
                        if not isize_res:
                            break
                        iesize, isize_len, iunknown = isize_res
                        ipayload = ipos + ieid_len + isize_len
                        if ieid == 0x4461 and not iunknown and 1 <= iesize <= 8:  # DateUTC
                            raw = f.read(iesize)
                            if len(raw) == iesize:
                                ns = int.from_bytes(raw, byteorder="big", signed=True)
                                dt = (MATROSKA_EPOCH + timedelta(microseconds=ns / 1000.0)).astimezone()
                                if 1990 <= dt.year <= 2100:
                                    return dt, "mkv:DateUTC"
                        if iunknown:
                            break
                        ipos = ipayload + iesize
                    break

                if is_unknown or elem_end <= pos:
                    break
                pos = elem_end
    except (OSError, OverflowError, ValueError):
        return None
    return None


def extract_date_from_external_tools(media_path: Path, is_photo: bool = False) -> Optional[Tuple[datetime, str]]:
    """Fallback to exiftool, sips (photos), or ffprobe (videos)."""
    if _EXIFTOOL_PATH:
        try:
            proc = subprocess.run(
                [
                    _EXIFTOOL_PATH,
                    "-s3",
                    "-d",
                    "%Y-%m-%dT%H:%M:%S%z",
                    "-DateTimeOriginal",
                    "-CreationDate",
                    "-CreateDate",
                    "-MediaCreateDate",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in proc.stdout.splitlines():
                dt = parse_date_string(line)
                if dt:
                    return dt, "exiftool"
        except (OSError, subprocess.SubprocessError):
            pass

    if is_photo and _SIPS_PATH:
        try:
            proc = subprocess.run(
                [_SIPS_PATH, "-g", "creation", str(media_path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in proc.stdout.splitlines():
                if "creation:" in line and "<nil>" not in line:
                    raw = line.split("creation:", 1)[1].strip()
                    dt = parse_date_string(raw, convert_utc_to_local=False)
                    if dt:
                        return dt, "sips"
        except (OSError, subprocess.SubprocessError):
            pass

    if not is_photo and _FFPROBE_PATH:
        try:
            proc = subprocess.run(
                [
                    _FFPROBE_PATH,
                    "-v",
                    "quiet",
                    "-show_entries",
                    "format_tags=creation_time:stream_tags=creation_time",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in proc.stdout.splitlines():
                dt = parse_date_string(line)
                if dt:
                    return dt, "ffprobe"
        except (OSError, subprocess.SubprocessError):
            pass

    return None


def extract_date_from_mdls(media_path: Path) -> Optional[Tuple[datetime, str]]:
    """Query macOS Spotlight kMDItemContentCreationDate (note: may reflect file birthtime)."""
    if not _MDLS_PATH:
        return None
    try:
        proc = subprocess.run(
            [_MDLS_PATH, "-raw", "-name", "kMDItemContentCreationDate", str(media_path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        raw = proc.stdout.strip()
        if raw and raw != "(null)":
            dt = parse_date_string(raw)
            if dt:
                return dt, "mdls"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def extract_date_from_filename(path: Path) -> Optional[Tuple[datetime, str]]:
    """Extract a calendar date from the filename stem (YYYY-MM-DD, YYYYMMDD, MM-DD-YYYY, etc.)."""
    stem = path.stem
    for pattern in (FILENAME_YMD_DELIM_RE, FILENAME_YMD_COMPACT_RE, FILENAME_MDY_DELIM_RE):
        m = pattern.search(stem)
        if not m:
            continue
        year = int(m.group("y"))
        month = int(m.group("m"))
        day = int(m.group("d"))
        try:
            return datetime(year, month, day), "filename"
        except ValueError:
            continue
    return None


def extract_date_from_filesystem(path: Path) -> Tuple[datetime, str]:
    """Final fallback: earliest valid filesystem timestamp (birthtime vs mtime)."""
    st = path.stat()
    mtime = st.st_mtime
    birthtime = getattr(st, "st_birthtime", None)
    if birthtime and 0 < birthtime < mtime:
        return datetime.fromtimestamp(birthtime).astimezone(), "fs:birthtime"
    return datetime.fromtimestamp(mtime).astimezone(), "fs:mtime"


def choose_shoot_date(
    media_path: Path,
    embedded: Optional[Tuple[datetime, str]],
    date_priority: str = "auto",
) -> Tuple[datetime, str]:
    """Combine embedded metadata, filename date, mdls, and filesystem created/modified time."""
    filename_date = extract_date_from_filename(media_path)

    if date_priority == "filename":
        if filename_date:
            return filename_date
        if embedded:
            return embedded
        return extract_date_from_mdls(media_path) or extract_date_from_filesystem(media_path)

    if date_priority == "metadata":
        if embedded:
            return embedded
        if filename_date:
            return filename_date
        return extract_date_from_mdls(media_path) or extract_date_from_filesystem(media_path)

    if date_priority == "earliest":
        candidates: List[Tuple[datetime, str]] = []
        if embedded:
            candidates.append(embedded)
        if filename_date:
            candidates.append(filename_date)
        mdls_date = extract_date_from_mdls(media_path)
        if mdls_date:
            candidates.append(mdls_date)
        candidates.append(extract_date_from_filesystem(media_path))
        return min(candidates, key=lambda item: item[0].date())

    # Default 'auto':
    # - If both embedded camera metadata and filename date exist:
    #   prefer embedded when within 1 day (preserves local camera timezone over UTC filenames
    #   like Pixel PXL_*), but prefer filename when it is >1 day earlier (handles re-encoded
    #   or re-exported files whose embedded header reflects the later export date).
    # - If only one exists, use it (filename date beats mdls/filesystem birthtime).
    # - Otherwise fall back to mdls, then filesystem birthtime/mtime.
    if embedded and filename_date:
        day_diff = (embedded[0].date() - filename_date[0].date()).days
        if day_diff > 1:
            return filename_date
        return embedded
    if embedded:
        return embedded
    if filename_date:
        return filename_date
    return extract_date_from_mdls(media_path) or extract_date_from_filesystem(media_path)


def get_video_shoot_date(
    video_path: Path,
    sidecars: Sequence[Path],
    date_priority: str = "auto",
) -> Tuple[datetime, str]:
    """Determine when a video was shot using metadata, filename date, and created time."""
    embedded: Optional[Tuple[datetime, str]] = extract_date_from_xml(sidecars)

    if not embedded:
        ext = video_path.suffix.lower()
        if ext in MP4_EXTENSIONS:
            embedded = extract_date_from_mp4(video_path)
        elif ext in MKV_EXTENSIONS:
            embedded = extract_date_from_mkv(video_path)

    if not embedded:
        embedded = extract_date_from_external_tools(video_path, is_photo=False)

    return choose_shoot_date(video_path, embedded, date_priority=date_priority)


def get_photo_shoot_date(
    photo_path: Path,
    sidecars: Sequence[Path],
    date_priority: str = "auto",
) -> Tuple[datetime, str]:
    """Determine when a photo was shot using EXIF/metadata, filename date, and created time."""
    embedded: Optional[Tuple[datetime, str]] = extract_date_from_photo_exif(photo_path)

    if not embedded:
        embedded = extract_date_from_xml(sidecars)

    if not embedded:
        embedded = extract_date_from_external_tools(photo_path, is_photo=True)

    return choose_shoot_date(photo_path, embedded, date_priority=date_priority)


VERIFY_CHUNK_SIZE = 1024 * 1024


def get_part_path(dest_path: Path) -> Path:
    """Return the hidden staging path used for atomic, resumable transfers."""
    return dest_path.with_name(f".{dest_path.name}.part")


def verify_prefix_match(src: Path, candidate: Path, length: int) -> bool:
    """Verify that the first `length` bytes of candidate match src.

    Compares 100% of bytes for lengths <= 3 MB, and head + middle + tail 1 MB windows
    for larger files so resuming multi-GB footage stays fast while detecting mismatches
    or torn writes at the interruption point.
    """
    if length < 0:
        return False
    if length == 0:
        return True
    try:
        if src.stat().st_size < length or candidate.stat().st_size < length:
            return False
        with src.open("rb") as fsrc, candidate.open("rb") as fcand:
            if length <= 3 * VERIFY_CHUNK_SIZE:
                remaining = length
                while remaining > 0:
                    step = min(VERIFY_CHUNK_SIZE, remaining)
                    if fsrc.read(step) != fcand.read(step):
                        return False
                    remaining -= step
                return True

            offsets = (
                0,
                max(0, (length // 2) - (VERIFY_CHUNK_SIZE // 2)),
                length - VERIFY_CHUNK_SIZE,
            )
            for off in offsets:
                fsrc.seek(off)
                fcand.seek(off)
                if fsrc.read(VERIFY_CHUNK_SIZE) != fcand.read(VERIFY_CHUNK_SIZE):
                    return False
            return True
    except OSError:
        return False


def files_are_identical(path_a: Path, path_b: Path) -> bool:
    """Check whether two files have identical size and matching content fingerprint."""
    try:
        size_a = path_a.stat().st_size
        size_b = path_b.stat().st_size
    except OSError:
        return False
    if size_a != size_b:
        return False
    return verify_prefix_match(path_a, path_b, size_a)


@dataclass
class TransferResolution:
    dest_path: Path
    action: str  # 'copy', 'skip', 'rename', 'resume', 'force'
    resume_offset: int = 0
    promote_existing: bool = False  # True when resuming a truncated file sitting at dest_path
    renamed: bool = False
    overwrites: bool = False


def resolve_destination_path(
    src: Path,
    dest_dir: Path,
    force: bool = False,
) -> TransferResolution:
    """Determine destination path and transfer action (copy, skip, resume, rename, or force)."""
    try:
        src_size = src.stat().st_size
    except OSError:
        src_size = 0

    if force:
        candidate = dest_dir / src.name
        return TransferResolution(
            dest_path=candidate,
            action="force",
            resume_offset=0,
            overwrites=candidate.exists() or get_part_path(candidate).exists(),
        )

    counter = 0
    while True:
        name = src.name if counter == 0 else f"{src.stem}_{counter}{src.suffix}"
        candidate = dest_dir / name
        part_path = get_part_path(candidate)
        is_renamed = counter > 0

        if candidate.exists():
            if files_are_identical(src, candidate):
                return TransferResolution(dest_path=candidate, action="skip", renamed=is_renamed)

            # Check if candidate is a truncated/partial copy of src (e.g. from an interrupted non-.part copy)
            try:
                cand_size = candidate.stat().st_size
            except OSError:
                cand_size = 0
            if 0 < cand_size < src_size and verify_prefix_match(src, candidate, cand_size):
                return TransferResolution(
                    dest_path=candidate,
                    action="resume",
                    resume_offset=cand_size,
                    promote_existing=True,
                    renamed=is_renamed,
                )

            counter += 1
            continue

        # Destination does not exist yet; check for a resumable .part staging file
        if part_path.exists():
            try:
                part_size = part_path.stat().st_size
            except OSError:
                part_size = 0
            if 0 < part_size <= src_size and verify_prefix_match(src, part_path, part_size):
                return TransferResolution(
                    dest_path=candidate,
                    action="resume",
                    resume_offset=part_size,
                    promote_existing=False,
                    renamed=is_renamed,
                )

        return TransferResolution(
            dest_path=candidate,
            action="rename" if is_renamed else "copy",
            resume_offset=0,
            renamed=is_renamed,
        )


def discover_media(
    source_dir: Path,
    exclude_dirs: Sequence[Path],
    recursive: bool,
    include_videos: bool,
    include_photos: bool,
    on_progress: Optional[Callable[[int, int, int, str], None]] = None,
) -> Tuple[List[Path], List[Path]]:
    """Find video and photo files under source_dir while skipping hidden files and exclude_dirs."""
    videos: List[Path] = []
    photos: List[Path] = []
    source_resolved = source_dir.resolve()
    excluded_resolved = [d.resolve() for d in exclude_dirs]
    dirs_scanned = 0

    def classify_file(fpath: Path) -> None:
        ext = fpath.suffix.lower()
        if include_videos and ext in VIDEO_EXTENSIONS:
            videos.append(fpath)
        elif include_photos and ext in PHOTO_EXTENSIONS:
            photos.append(fpath)

    if not recursive:
        dirs_scanned = 1
        if on_progress:
            on_progress(dirs_scanned, len(videos), len(photos), source_resolved.name)
        for idx, entry in enumerate(sorted(source_resolved.iterdir(), key=lambda p: p.name.lower()), 1):
            if entry.is_file() and not entry.name.startswith("."):
                classify_file(entry)
            if on_progress and idx % 25 == 0:
                on_progress(dirs_scanned, len(videos), len(photos), source_resolved.name)
        return videos, photos

    for root, dirs, files in os.walk(source_resolved, followlinks=False):
        root_path = Path(root)
        dirs_scanned += 1
        try:
            rel_dir = str(root_path.relative_to(source_resolved))
            display_dir = source_resolved.name if rel_dir == "." else rel_dir
        except ValueError:
            display_dir = root_path.name

        if on_progress:
            on_progress(dirs_scanned, len(videos), len(photos), display_dir)

        kept_dirs: List[str] = []
        for d in sorted(dirs):
            if d.startswith("."):
                continue
            full_d = (root_path / d).resolve()
            if any(full_d == ex or ex in full_d.parents for ex in excluded_resolved):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for idx, fname in enumerate(sorted(files), 1):
            if fname.startswith("."):
                continue
            classify_file(root_path / fname)
            if on_progress and idx % 25 == 0:
                on_progress(dirs_scanned, len(videos), len(photos), display_dir)

    return videos, photos


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="./import_media.py",
        description=(
            "Copy videos, Insta360 360° videos, photos, and their associated metadata "
            "into <project>/01_source_files/ organized by shoot date."
        ),
    )
    parser.add_argument(
        "sources",
        nargs="+",
        type=Path,
        help="Folder(s) to search for media files and associated metadata.",
    )
    parser.add_argument(
        "-p",
        "--project",
        type=Path,
        default=Path.cwd(),
        help="Project directory (default: current working directory).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview what would be copied without creating folders or copying files.",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="Only search the top level of each source folder.",
    )
    parser.add_argument(
        "--move",
        action="store_true",
        help="Move files instead of copying them.",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force copy all files from scratch, overwriting existing files and ignoring partial transfers.",
    )
    filter_group = parser.add_mutually_exclusive_group()
    filter_group.add_argument(
        "--videos-only",
        action="store_true",
        help="Only import video files (regular + Insta360) and their sidecars.",
    )
    filter_group.add_argument(
        "--photos-only",
        action="store_true",
        help="Only import photo files and their sidecars.",
    )
    parser.add_argument(
        "--date-priority",
        choices=("auto", "filename", "metadata", "earliest"),
        default="auto",
        help=(
            "How to resolve shoot date when both filename date and metadata/created time exist: "
            "'auto' (default: prefers embedded camera metadata unless filename is >1 day earlier; "
            "filename beats filesystem timestamps), 'filename', 'metadata', or 'earliest'."
        ),
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Disable live progress UI and print plain line-by-line output.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show how each file's shoot date was detected.",
    )
    return parser.parse_args(argv)


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
CATEGORY_ORDER = ("Videos", "360 Videos", "Photos", "Metadata")


class Theme:
    """Minimal ANSI color helper (automatically disabled when non-TTY or NO_COLOR is set)."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.enabled else text

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def bold_cyan(self, text: str) -> str:
        return self._wrap("1;36", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def bold_green(self, text: str) -> str:
        return self._wrap("1;32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def magenta(self, text: str) -> str:
        return self._wrap("35", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)


@dataclass
class PlannedTransfer:
    src: Path
    dest_dir: Path
    category: str
    ext: str
    size: int
    is_primary: bool
    shoot_dt: datetime
    date_source: str


def format_bytes(num_bytes: float) -> str:
    """Format byte counts into human-readable units."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            if unit in ("GB", "TB"):
                return f"{val:.2f} {unit}"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def format_duration(seconds: float) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    secs = max(0, int(round(seconds)))
    hours, rem = divmod(secs, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def visible_len(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def truncate_ansi(text: str, max_width: int) -> str:
    """Truncate a string containing ANSI escape codes to at most max_width visible chars."""
    if max_width <= 0:
        return ""
    if visible_len(text) <= max_width:
        return text

    out: List[str] = []
    vis = 0
    limit = max(1, max_width - 1)
    i = 0
    n = len(text)
    has_ansi = False

    while i < n and vis < limit:
        if text[i] == "\x1b":
            m = ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                has_ansi = True
                continue
        out.append(text[i])
        vis += 1
        i += 1

    out.append("…")
    if has_ansi:
        out.append("\x1b[0m")
    return "".join(out)


def copy_file_with_progress(
    src: Path,
    dst: Path,
    on_chunk: Callable[[int], None],
    resume_offset: int = 0,
    promote_existing: bool = False,
) -> None:
    """Copy src to dst via an atomic .part staging file with byte-level resume support.

    If interrupted (e.g. Ctrl+C or disconnected drive), the partial .part file is kept
    so a subsequent run resumes from the last written byte.
    """
    chunk_size = 1024 * 1024
    part_path = get_part_path(dst)
    src_size = src.stat().st_size

    if promote_existing and dst.exists():
        os.replace(dst, part_path)

    try:
        if resume_offset > 0 and resume_offset >= src_size and part_path.exists():
            # Already fully copied into .part prior to atomic rename
            shutil.copystat(src, part_path)
            os.replace(part_path, dst)
            return

        if resume_offset > 0 and part_path.exists():
            with src.open("rb") as fsrc, part_path.open("r+b") as fdst:
                fsrc.seek(resume_offset)
                fdst.seek(resume_offset)
                fdst.truncate(resume_offset)
                while True:
                    buf = fsrc.read(chunk_size)
                    if not buf:
                        break
                    fdst.write(buf)
                    on_chunk(len(buf))
        else:
            with src.open("rb") as fsrc, part_path.open("wb") as fdst:
                while True:
                    buf = fsrc.read(chunk_size)
                    if not buf:
                        break
                    fdst.write(buf)
                    on_chunk(len(buf))

        shutil.copystat(src, part_path)
        os.replace(part_path, dst)
    except BaseException:
        # Keep non-empty .part files so the next run can resume; remove empty 0-byte .part files
        try:
            if part_path.exists() and part_path.stat().st_size == 0:
                part_path.unlink()
        except OSError:
            pass
        raise


def move_file_with_progress(
    src: Path,
    dst: Path,
    size: int,
    on_chunk: Callable[[int], None],
    resume_offset: int = 0,
    promote_existing: bool = False,
) -> None:
    """Move src to dst, falling back to resumable atomic copy + delete across devices."""
    if resume_offset == 0 and not promote_existing:
        try:
            os.replace(src, dst)
            on_chunk(size)
            return
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    copy_file_with_progress(
        src,
        dst,
        on_chunk,
        resume_offset=resume_offset,
        promote_existing=promote_existing,
    )
    src.unlink()


def print_type_counts(
    theme: Theme,
    items_by_category: Dict[str, Counter],
    title: str,
    total_files: int,
    total_bytes: int,
    copied_by_cat: Optional[Counter] = None,
    skipped_by_cat: Optional[Counter] = None,
) -> None:
    """Render a clean breakdown of file counts by media category and uppercase extension."""
    header_stats = f"{total_files} file{'s' if total_files != 1 else ''} · {format_bytes(total_bytes)}"
    print(f"{theme.bold(title)} {theme.dim(f'({header_stats})')}")

    cat_colors = {
        "Videos": theme.cyan,
        "360 Videos": theme.magenta,
        "Photos": theme.green,
        "Metadata": theme.yellow,
    }

    for cat in CATEGORY_ORDER:
        ext_counts = items_by_category.get(cat)
        if not ext_counts:
            continue
        cat_total = sum(ext_counts.values())
        ext_summary = ", ".join(f"{ext}: {cnt}" for ext, cnt in sorted(ext_counts.items()))
        color_fn = cat_colors.get(cat, theme.bold)
        label = color_fn(f"{cat:<11}")
        count_str = theme.bold(f"{cat_total:>4}")

        detail_parts = [ext_summary]
        if copied_by_cat is not None and skipped_by_cat is not None:
            c_cnt = copied_by_cat.get(cat, 0)
            s_cnt = skipped_by_cat.get(cat, 0)
            if s_cnt > 0:
                detail_parts.append(f"{c_cnt} copied, {s_cnt} skipped")

        detail = theme.dim(f"({' · '.join(detail_parts)})")
        print(f"  {label} {count_str}  {detail}")


class StatusSpinner:
    """Single-line animated spinner for filesystem crawling and metadata reading."""

    def __init__(self, theme: Theme, enabled: bool) -> None:
        self.theme = theme
        self.enabled = enabled
        self.idx = 0
        self.last_draw = 0.0
        self.active = False

    def __enter__(self) -> "StatusSpinner":
        if self.enabled:
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()
            self.active = True
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.enabled and self.active:
            sys.stdout.write("\r\x1b[2K\x1b[?25h")
            sys.stdout.flush()
            self.active = False

    def update(self, message: str, force: bool = False) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        if not force and (now - self.last_draw) < 0.06:
            return
        self.last_draw = now
        frame = self.theme.bold_cyan(SPINNER_FRAMES[self.idx % len(SPINNER_FRAMES)])
        self.idx += 1
        cols = max(40, shutil.get_terminal_size(fallback=(100, 24)).columns)
        line = truncate_ansi(f"{frame} {message}", cols - 1)
        sys.stdout.write(f"\r\x1b[2K{line}")
        sys.stdout.flush()


class TransferUI:
    """Live terminal dashboard with a scrolling file feed and byte/file progress bar."""

    def __init__(
        self,
        theme: Theme,
        total_files: int,
        total_bytes: int,
        live: bool,
        op_verb: str,
    ) -> None:
        self.theme = theme
        self.total_files = max(1, total_files)
        self.total_bytes = total_bytes
        self.live = live
        self.op_verb = op_verb

        self.completed_files = 0
        self.completed_bytes = 0
        self.transferred_bytes = 0
        self.start_time = time.monotonic()
        self.last_draw = 0.0
        self.spinner_idx = 0

        self.scroll_lines = 8
        self.history: Deque[str] = deque(maxlen=self.scroll_lines)
        self.active_line: Optional[str] = None
        self.drawn_height = 0

    def __enter__(self) -> "TransferUI":
        if self.live:
            term = shutil.get_terminal_size(fallback=(100, 24))
            self.scroll_lines = max(1, min(8, self.total_files, term.lines - 10))
            self.history = deque(maxlen=self.scroll_lines)
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()
            self.render(force=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.live:
            if exc_type is None:
                self.active_line = None
                self.render(force=True)
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()

    def set_active(
        self,
        name: str,
        rel_dest: Path,
        file_done: int,
        file_total: int,
        verb: Optional[str] = None,
    ) -> None:
        if not self.live:
            return
        self.spinner_idx = (self.spinner_idx + 1) % len(SPINNER_FRAMES)
        spinner = self.theme.bold_cyan(SPINNER_FRAMES[self.spinner_idx])
        pct_str = ""
        if file_total > 0 and file_done < file_total:
            pct = (file_done / file_total) * 100.0
            pct_str = " " + self.theme.cyan(f"({pct:4.0f}%)")
        active_verb = verb or self.op_verb
        self.active_line = (
            f" {spinner} {self.theme.cyan(f'{active_verb:<6}')} "
            f"{self.theme.bold(name)} {self.theme.dim('->')} {rel_dest}{pct_str}"
        )

    def add_completed(self, status: str, name: str, rel_dest: Path, extra: str = "") -> None:
        if status == "skip":
            icon = self.theme.dim("·")
            tag = self.theme.dim("SKIP  ")
            line = f" {icon} {tag} {self.theme.dim(name)} {self.theme.dim('->')} {self.theme.dim(str(rel_dest))}"
            if extra:
                line += f" {self.theme.dim(extra)}"
        elif status == "resume":
            icon = self.theme.cyan("✓")
            tag = self.theme.cyan("RESUME")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.cyan(extra)}"
        elif status == "force":
            icon = self.theme.yellow("✓")
            tag = self.theme.yellow("FORCE ")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.yellow(extra)}"
        elif status == "rename":
            icon = self.theme.yellow("✓")
            tag = self.theme.yellow(f"{self.op_verb}*")
            line = f" {icon} {tag:<6} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.yellow(extra)}"
        else:
            icon = self.theme.green("✓")
            tag = self.theme.green(f"{self.op_verb:<6}")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.dim(extra)}"

        if self.live:
            self.history.append(line)
            self.active_line = None
            self.render(force=True)
        else:
            print(line)

    def advance_bytes(self, delta: int, transferred: bool = True) -> None:
        self.completed_bytes += delta
        if transferred:
            self.transferred_bytes += delta

    def _build_progress_line(self, cols: int) -> str:
        if self.total_bytes > 0:
            ratio = min(1.0, self.completed_bytes / self.total_bytes)
        else:
            ratio = min(1.0, self.completed_files / self.total_files)

        elapsed = max(0.001, time.monotonic() - self.start_time)

        pct_text = f"{ratio * 100:5.1f}%"
        files_text = f"{self.completed_files}/{self.total_files} files"
        bytes_text = f"{format_bytes(self.completed_bytes)}/{format_bytes(self.total_bytes)}"

        parts = [self.theme.bold(pct_text), files_text, bytes_text]
        if ratio < 1.0:
            if elapsed >= 1.0 and self.transferred_bytes > 0:
                speed = self.transferred_bytes / elapsed
                parts.append(f"{format_bytes(speed)}/s")
            parts.append(format_duration(elapsed))
        else:
            parts.append(self.theme.bold_green(f"Done in {format_duration(elapsed)}"))

        stats = " " + self.theme.dim(" · ").join(parts)
        bar_width = max(12, min(36, cols - visible_len(stats) - 4))
        filled = int(round(bar_width * ratio))
        bar_fill = "█" * filled
        bar_empty = "░" * (bar_width - filled)
        bar_color = self.theme.green if ratio >= 1.0 else self.theme.cyan
        bar = f"[{bar_color(bar_fill)}{self.theme.dim(bar_empty)}]"
        return truncate_ansi(bar + stats, cols - 1)

    def render(self, force: bool = False) -> None:
        if not self.live:
            return
        now = time.monotonic()
        if not force and (now - self.last_draw) < 0.05:
            return
        self.last_draw = now

        term = shutil.get_terminal_size(fallback=(100, 24))
        cols = max(50, term.columns)
        inner_width = cols - 3

        title_text = " Moving Files " if self.op_verb == "MOVE" else " Copying Files "
        top_fill = max(0, cols - len(title_text) - 4)
        top_border = self.theme.dim("┌─") + self.theme.bold(title_text) + self.theme.dim("─" * top_fill + "┐")
        bottom_border = self.theme.dim("└" + "─" * max(0, cols - 3) + "┘")

        visible_entries: List[str] = list(self.history)
        if self.active_line is not None:
            if len(visible_entries) >= self.scroll_lines:
                visible_entries = visible_entries[-(self.scroll_lines - 1) :]
            visible_entries.append(self.active_line)
        else:
            visible_entries = visible_entries[-self.scroll_lines :]

        lines: List[str] = [top_border]
        for idx in range(self.scroll_lines):
            content = visible_entries[idx] if idx < len(visible_entries) else ""
            clipped = truncate_ansi(content, inner_width)
            pad = max(0, inner_width - visible_len(clipped))
            lines.append(f"{self.theme.dim('│')}{clipped}{' ' * pad}{self.theme.dim('│')}")
        lines.append(bottom_border)
        lines.append(self._build_progress_line(cols))

        buf: List[str] = []
        if self.drawn_height > 0:
            buf.append(f"\x1b[{self.drawn_height}A")
        for ln in lines:
            buf.append(f"\r\x1b[2K{ln}\n")
        self.drawn_height = len(lines)
        sys.stdout.write("".join(buf))
        sys.stdout.flush()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    project_dir = args.project.expanduser().resolve()
    source_files_root = project_dir / "01_source_files"
    video_root = source_files_root / "00_video"
    photo_root = source_files_root / "02_photo"
    video_360_root = source_files_root / "03_360_video"

    if not source_files_root.is_dir() or not any(
        d.is_dir() for d in (video_root, photo_root, video_360_root)
    ):
        print(
            f"Error: Expected '01_source_files' with media folders inside {project_dir}.\n"
            "Run this script from a project folder (based on project_template), "
            "or pass --project /path/to/project.",
            file=sys.stderr,
        )
        return 1

    valid_sources: List[Path] = []
    for src in args.sources:
        resolved = src.expanduser().resolve()
        if not resolved.is_dir():
            print(f"Error: Source folder does not exist or is not a directory: {src}", file=sys.stderr)
            return 1
        valid_sources.append(resolved)

    is_tty = sys.stdout.isatty()
    use_color = is_tty and not args.plain and ("NO_COLOR" not in os.environ)
    use_spinner = is_tty and not args.plain
    use_live_ui = is_tty and not args.plain and not args.dry_run
    theme = Theme(enabled=use_color)

    include_videos = not args.photos_only
    include_photos = not args.videos_only

    all_videos: List[Path] = []
    all_photos: List[Path] = []
    plan: List[PlannedTransfer] = []
    seen_files: Set[Path] = set()

    def add_planned_bundle(
        primary: Path,
        sidecars: List[Path],
        dest_dir: Path,
        primary_category: str,
        shoot_dt: datetime,
        date_source: str,
    ) -> None:
        for idx, fpath in enumerate([primary] + sidecars):
            seen_files.add(fpath)
            try:
                fsize = fpath.stat().st_size
            except OSError:
                fsize = 0
            plan.append(
                PlannedTransfer(
                    src=fpath,
                    dest_dir=dest_dir,
                    category=primary_category if idx == 0 else "Metadata",
                    ext=fpath.suffix.lstrip(".").upper() or "FILE",
                    size=fsize,
                    is_primary=(idx == 0),
                    shoot_dt=shoot_dt,
                    date_source=date_source,
                )
            )

    try:
        with StatusSpinner(theme=theme, enabled=use_spinner) as spinner:
            total_dirs = 0
            spinner.update(theme.bold("Scanning folders…"), force=True)

            for src in valid_sources:
                base_dirs = total_dirs
                base_vids = len(all_videos)
                base_phs = len(all_photos)

                def on_crawl(dirs_n: int, vids_n: int, phs_n: int, current_dir: str) -> None:
                    nonlocal total_dirs
                    total_dirs = base_dirs + dirs_n
                    v_tot = base_vids + vids_n
                    p_tot = base_phs + phs_n
                    stats = f"{total_dirs} dir{'s' if total_dirs != 1 else ''}"
                    if include_videos:
                        stats += f" · {v_tot} video{'s' if v_tot != 1 else ''}"
                    if include_photos:
                        stats += f" · {p_tot} photo{'s' if p_tot != 1 else ''}"
                    spinner.update(
                        f"{theme.bold('Scanning…')} {stats} {theme.dim('· ' + current_dir)}"
                    )

                vids, phs = discover_media(
                    src,
                    exclude_dirs=[video_root, photo_root, video_360_root],
                    recursive=not args.no_recursive,
                    include_videos=include_videos,
                    include_photos=include_photos,
                    on_progress=on_crawl if use_spinner else None,
                )
                all_videos.extend(vids)
                all_photos.extend(phs)

            if not all_videos and not all_photos:
                pass
            else:
                # Group sibling photo stems by directory so Live Photo .aae/.xmp sidecars stay with the photo
                photo_stems_by_dir: Dict[Path, Set[str]] = {}
                for ph in all_photos:
                    photo_stems_by_dir.setdefault(ph.parent, set()).add(ph.stem.lower())

                # Process RAW photos before non-RAW in each directory so bare-stem .xmp sidecars pair with RAW first
                all_photos.sort(
                    key=lambda p: (
                        str(p.parent).lower(),
                        0 if p.suffix.lower() in RAW_PHOTO_EXTENSIONS else 1,
                        p.name.lower(),
                    )
                )

                total_primary = len(all_videos) + len(all_photos)
                processed_primary = 0

                # 1. Videos (regular + Insta360)
                for video in all_videos:
                    processed_primary += 1
                    spinner.update(
                        f"{theme.bold('Reading metadata…')} {processed_primary}/{total_primary} "
                        f"{theme.dim('· ' + video.name)}"
                    )
                    if video in seen_files:
                        continue
                    seen_files.add(video)

                    sibling_photo_stems = photo_stems_by_dir.get(video.parent, set())
                    sidecars = [s for s in find_video_sidecars(video, sibling_photo_stems) if s not in seen_files]
                    shoot_dt, date_source = get_video_shoot_date(video, sidecars, date_priority=args.date_priority)
                    month_dir = f"{shoot_dt.month:02d}"
                    day_dir = f"{shoot_dt.day:02d}"
                    is_360 = is_insta360_video(video, sidecars)
                    target_root = video_360_root if is_360 else video_root
                    dest_dir = target_root / month_dir / day_dir
                    add_planned_bundle(
                        video,
                        sidecars,
                        dest_dir,
                        primary_category="360 Videos" if is_360 else "Videos",
                        shoot_dt=shoot_dt,
                        date_source=date_source,
                    )

                # 2. Photos
                for photo in all_photos:
                    processed_primary += 1
                    spinner.update(
                        f"{theme.bold('Reading metadata…')} {processed_primary}/{total_primary} "
                        f"{theme.dim('· ' + photo.name)}"
                    )
                    if photo in seen_files:
                        continue
                    seen_files.add(photo)

                    sidecars = [s for s in find_photo_sidecars(photo) if s not in seen_files]
                    shoot_dt, date_source = get_photo_shoot_date(photo, sidecars, date_priority=args.date_priority)
                    month_dir = f"{shoot_dt.month:02d}"
                    day_dir = f"{shoot_dt.day:02d}"
                    file_type_dir = photo.suffix.lstrip(".").upper()
                    dest_dir = photo_root / month_dir / day_dir / file_type_dir
                    add_planned_bundle(
                        photo,
                        sidecars,
                        dest_dir,
                        primary_category="Photos",
                        shoot_dt=shoot_dt,
                        date_source=date_source,
                    )
    except KeyboardInterrupt:
        print(f"\n{theme.red('Cancelled by user.')}", file=sys.stderr)
        return 130

    if not all_videos and not all_photos:
        print("No media files found.")
        return 0

    # Compute upfront counts by category & extension
    planned_by_cat: Dict[str, Counter] = {}
    for item in plan:
        planned_by_cat.setdefault(item.category, Counter())[item.ext] += 1

    total_files = len(plan)
    total_bytes = sum(item.size for item in plan)
    op_verb = "MOVE" if args.move else "COPY"

    # Header & upfront breakdown
    mode_tags: List[str] = []
    if args.dry_run:
        mode_tags.append(theme.yellow("[DRY RUN]"))
    if args.force:
        mode_tags.append(theme.yellow("[FORCE]"))
    tag_suffix = (" " + " ".join(mode_tags)) if mode_tags else ""
    print(f"{theme.bold_cyan('shootkit · import_media')}{tag_suffix}")
    print(f"{theme.dim('Project:')} {project_dir}\n")
    print_type_counts(theme, planned_by_cat, "Found", total_files, total_bytes)
    print()

    copied_count = 0
    resumed_count = 0
    skipped_count = 0
    renamed_count = 0
    copied_by_cat: Counter = Counter()
    skipped_by_cat: Counter = Counter()

    start_time = time.monotonic()

    try:
        with TransferUI(
            theme=theme,
            total_files=total_files,
            total_bytes=total_bytes,
            live=use_live_ui,
            op_verb=op_verb,
        ) as ui:
            for item in plan:
                res = resolve_destination_path(item.src, item.dest_dir, force=args.force)
                dest_path = res.dest_path
                action = res.action
                rel_dest = dest_path.relative_to(project_dir)

                if action == "skip":
                    # Clean up any leftover .part file next to a completed destination
                    if not args.dry_run:
                        stray_part = get_part_path(dest_path)
                        if stray_part.exists():
                            try:
                                stray_part.unlink()
                            except OSError:
                                pass
                    skipped_count += 1
                    skipped_by_cat[item.category] += 1
                    ui.completed_files += 1
                    ui.advance_bytes(item.size, transferred=False)
                    ui.add_completed("skip", item.src.name, rel_dest, "(already exists)")
                    continue

                extra_parts: List[str] = []
                if args.verbose and item.is_primary:
                    extra_parts.append(f"[{item.shoot_dt.strftime('%Y-%m-%d')} via {item.date_source}]")
                if action == "resume":
                    extra_parts.append(f"(resumed from {format_bytes(res.resume_offset)})")
                if action == "force" and res.overwrites:
                    extra_parts.append("(overwritten)")
                if res.renamed:
                    extra_parts.append("(renamed)")
                    renamed_count += 1
                extra_str = " ".join(extra_parts)

                if args.dry_run:
                    copied_count += 1
                    if action == "resume":
                        resumed_count += 1
                    copied_by_cat[item.category] += 1
                    ui.completed_files += 1
                    ui.advance_bytes(item.size, transferred=True)
                    ui.add_completed(action, item.src.name, rel_dest, extra_str)
                    continue

                item.dest_dir.mkdir(parents=True, exist_ok=True)
                file_done = res.resume_offset
                if res.resume_offset > 0:
                    ui.advance_bytes(res.resume_offset, transferred=False)

                active_verb = "RESUME" if action == "resume" else ("FORCE" if action == "force" else op_verb)
                ui.set_active(item.src.name, rel_dest, file_done, item.size, verb=active_verb)
                ui.render(force=True)

                def on_chunk(nbytes: int) -> None:
                    nonlocal file_done
                    file_done += nbytes
                    ui.advance_bytes(nbytes, transferred=True)
                    ui.set_active(item.src.name, rel_dest, file_done, item.size, verb=active_verb)
                    ui.render()

                if args.move:
                    move_file_with_progress(
                        item.src,
                        dest_path,
                        item.size,
                        on_chunk,
                        resume_offset=res.resume_offset,
                        promote_existing=res.promote_existing,
                    )
                else:
                    copy_file_with_progress(
                        item.src,
                        dest_path,
                        on_chunk,
                        resume_offset=res.resume_offset,
                        promote_existing=res.promote_existing,
                    )

                copied_count += 1
                if action == "resume":
                    resumed_count += 1
                copied_by_cat[item.category] += 1
                ui.completed_files += 1
                ui.add_completed(action, item.src.name, rel_dest, extra_str)
    except KeyboardInterrupt:
        print(
            f"\n{theme.red('Cancelled by user.')} "
            f"{theme.dim('Partial transfer saved — re-run the same command to resume.')}",
            file=sys.stderr,
        )
        return 130

    elapsed = time.monotonic() - start_time
    verb_past = "moved" if args.move else "copied"
    prefix = "[DRY RUN] Would have " if args.dry_run else ""

    print()
    summary_parts = [f"{prefix}{verb_past} {copied_count}"]
    if resumed_count:
        summary_parts.append(f"resumed {resumed_count}")
    summary_parts.append(f"skipped {skipped_count}")
    if renamed_count:
        summary_parts.append(f"renamed {renamed_count}")
    if not args.dry_run:
        summary_parts.append(f"in {format_duration(elapsed)}")

    print(f"{theme.bold_green('Summary')} {theme.dim('(' + ' · '.join(summary_parts) + ')')}")
    for cat in CATEGORY_ORDER:
        ext_counts = planned_by_cat.get(cat)
        if not ext_counts:
            continue
        ext_summary = ", ".join(f"{ext}: {cnt}" for ext, cnt in sorted(ext_counts.items()))
        c_cnt = copied_by_cat.get(cat, 0)
        s_cnt = skipped_by_cat.get(cat, 0)
        status_bits = f"{c_cnt} {verb_past}" + (f", {s_cnt} skipped" if s_cnt else "")
        print(f"  {cat:<11} {status_bits:<22} {theme.dim(f'({ext_summary})')}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
