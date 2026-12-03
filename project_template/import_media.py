#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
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
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Self, TypeVar

VIDEO_EXTENSIONS: set[str] = {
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

RAW_PHOTO_EXTENSIONS: set[str] = {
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

STANDARD_PHOTO_EXTENSIONS: set[str] = {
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

VIDEO_METADATA_EXTENSIONS: set[str] = {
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

PHOTO_METADATA_EXTENSIONS: set[str] = {
    ".xmp",
    ".aae",
    ".xml",
    ".json",
    ".dop",
    ".pp3",
    ".cos",
    ".on1",
}

VIDEO_360_EXTENSIONS: set[str] = {".insv"}
VIDEO_360_METADATA_EXTENSIONS: set[str] = {
    ".lrv",
    ".xml",
    ".xmp",
    ".insprj",
    ".gyro",
    ".thm",
    ".srt",
    ".json",
}

class DatePriority(StrEnum):
    AUTO = "auto"
    FILENAME = "filename"
    METADATA = "metadata"
    EARLIEST = "earliest"


class SortOrder(StrEnum):
    SMALLEST = "smallest"
    LARGEST = "largest"
    DATE = "date"
    DEFAULT = "default"


class PostVerifyMode(StrEnum):
    NONE = "none"
    FAST = "fast"
    FULL = "full"


class VerifyMode(StrEnum):
    FAST = "fast"
    FULL = "full"


class TransferAction(StrEnum):
    COPY = "copy"
    SKIP = "skip"
    RENAME = "rename"
    RESUME = "resume"
    FORCE = "force"


class VerifyIssueKind(StrEnum):
    MISSING = "missing"
    PARTIAL = "partial"
    SIZE = "size"
    CORRUPT = "corrupt"


_EnumT = TypeVar("_EnumT", bound=StrEnum)

VALID_FOLDER_PLACEHOLDERS: set[str] = {"year", "month", "day", "date", "file_type", "ext"}
DEFAULT_CONFIG_NAME = "import_media.toml"
MANIFEST_FILENAME = ".import_media_manifest.json"
MANIFEST_VERSION = 1


def _format_errno(exc: OSError) -> str:
    """Format an OSError with its exception class, errno code/name, and OS message."""
    err_no = exc.errno
    err_msg = exc.strerror or str(exc)
    if err_no is not None:
        err_name = errno.errorcode.get(err_no)
        code_str = f"errno {err_no} {err_name}" if err_name else f"errno {err_no}"
        return f"{type(exc).__name__} ({code_str}): {err_msg}"
    return f"{type(exc).__name__}: {err_msg}"


def _hint_for_os_error(exc: OSError) -> str | None:
    """Return an actionable troubleshooting hint for common filesystem/OS errors."""
    err_no = exc.errno
    if err_no in {errno.EPERM, errno.EACCES}:
        return (
            "Check read/write permissions, macOS locked flags (`chflags -R nouchg <path>`), "
            "volume ownership, and macOS System Settings > Privacy & Security > Files & Folders."
        )
    if err_no == errno.ENOSPC:
        return (
            "Destination volume is out of free disk space. "
            "Free up space and re-run the same command to resume."
        )
    if err_no == errno.EROFS:
        return (
            "Destination filesystem is mounted read-only "
            "(check the drive/SD card write-protect switch or remount read-write)."
        )
    if err_no == errno.ENOENT:
        return (
            "A file or drive disappeared mid-transfer "
            "(check if an external drive or network share disconnected, then re-run to resume)."
        )
    if err_no in {errno.EIO, errno.ENXIO, getattr(errno, "ESTALE", -1)}:
        return (
            "I/O or disconnected volume error — check cables, SD card reader, "
            "or NAS connection, then re-run to resume."
        )
    if err_no == errno.ENAMETOOLONG:
        return "Path exceeds filesystem length limits (shorten destination or folder_format in import_media.toml)."
    if err_no == errno.EINVAL:
        return (
            "The destination filesystem (e.g. exFAT/FAT32) may reject characters "
            "in the filename (such as ':', '?', '*', '<', '>', '|') or path."
        )
    if err_no == getattr(errno, "EDQUOT", -1):
        return "Disk quota exceeded on the destination volume."
    if err_no in {errno.EISDIR, errno.ENOTDIR}:
        return "A path component conflicts between a file and a folder at the destination."
    return None


class ImportMediaError(Exception):
    """Structured user-facing error with operation context, paths, OS reason, and hint."""

    def __init__(
        self,
        operation: str,
        reason: str,
        *,
        src: Path | None = None,
        dst: Path | None = None,
        staging: Path | None = None,
        hint: str | None = None,
        completed_files: int = 0,
    ) -> None:
        self.operation = operation
        self.reason = reason
        self.src = src
        self.dst = dst
        self.staging = staging
        self.hint = hint
        self.completed_files = completed_files
        super().__init__(self.format_message())

    def format_message(self, theme: Theme | None = None) -> str:
        header = f"Error while {self.operation}:"
        if theme is not None:
            header = theme.red(header)

        rows: list[tuple[str, str]] = []
        if self.src is not None:
            rows.append(("Source:", str(self.src)))
        if self.dst is not None:
            rows.append(("Destination:", str(self.dst)))
        if self.staging is not None:
            rows.append(("Staging:", str(self.staging)))
        rows.append(("Reason:", self.reason))
        if self.hint:
            rows.append(("Hint:", self.hint))

        width = max(len(lbl) for lbl, _ in rows)
        lines = [header]
        for lbl, val in rows:
            padded = f"{lbl:<{width}}"
            styled_lbl = theme.dim(padded) if theme is not None else padded
            lines.append(f"  {styled_lbl} {val}")
        return "\n".join(lines)


def _os_error(
    operation: str,
    exc: OSError,
    *,
    src: Path | None = None,
    dst: Path | None = None,
    staging: Path | None = None,
    hint: str | None = None,
) -> ImportMediaError:
    """Wrap an OSError in an ImportMediaError with formatted errno details and a hint."""
    return ImportMediaError(
        operation=operation,
        reason=_format_errno(exc),
        src=src,
        dst=dst,
        staging=staging,
        hint=hint if hint is not None else _hint_for_os_error(exc),
    )


def _normalize_extensions(exts: Any, *, field_name: str = "extensions", cfg_path: Path | None = None) -> set[str]:
    """Normalize extension strings to lowercase with a leading dot (e.g. 'MP4' -> '.mp4')."""
    if isinstance(exts, (str, bytes)) or not isinstance(exts, Sequence):
        loc = f" in {cfg_path}" if cfg_path is not None else ""
        raise TypeError(
            f"Invalid {field_name}{loc}: expected a TOML array of strings "
            f'(e.g. [".mp4", ".mov"]), got {type(exts).__name__} ({exts!r}).'
        )
    result: set[str] = set()
    for raw in exts:
        if not isinstance(raw, str):
            loc = f" in {cfg_path}" if cfg_path is not None else ""
            raise TypeError(
                f"Invalid entry {raw!r} in {field_name}{loc}: expected string extensions "
                f"(got {type(raw).__name__})."
            )
        s = raw.strip().lower()
        if not s:
            continue
        if not s.startswith("."):
            s = "." + s
        result.add(s)
    return result


@dataclass
class MediaTypeConfig:
    key: str
    label: str
    destination: str
    folder_format: str
    extensions: set[str]
    sidecar_extensions: set[str] = field(default_factory=set)
    raw_extensions: set[str] = field(default_factory=set)
    detect_insta360_naming: bool = False

    @property
    def all_extensions(self) -> set[str]:
        return self.extensions | self.raw_extensions


@dataclass
class ImportConfig:
    date_priority: DatePriority
    sort_order: SortOrder
    recursive: bool
    verbose: bool
    scroll_lines: int
    post_verify: PostVerifyMode
    video: MediaTypeConfig
    video_360: MediaTypeConfig
    photo: MediaTypeConfig
    extra_types: list[MediaTypeConfig] = field(default_factory=list)
    config_path: Path | None = None

    @property
    def all_types(self) -> list[MediaTypeConfig]:
        return [self.video, self.video_360, self.photo, *self.extra_types]

    @property
    def all_video_extensions(self) -> set[str]:
        return self.video.extensions | self.video_360.extensions

    @property
    def all_video_sidecar_extensions(self) -> set[str]:
        return self.video.sidecar_extensions | self.video_360.sidecar_extensions

    @property
    def category_order(self) -> list[str]:
        order: list[str] = []
        for t in self.all_types:
            if t.label not in order:
                order.append(t.label)
        order.append("Metadata")
        return order


def default_config() -> ImportConfig:
    return ImportConfig(
        date_priority=DatePriority.AUTO,
        sort_order=SortOrder.SMALLEST,
        recursive=True,
        verbose=False,
        scroll_lines=10,
        post_verify=PostVerifyMode.NONE,
        video=MediaTypeConfig(
            key="video",
            label="Videos",
            destination="01_source_files/00_video",
            folder_format="{month}/{day}",
            extensions=set(VIDEO_EXTENSIONS) - set(VIDEO_360_EXTENSIONS),
            sidecar_extensions=set(VIDEO_METADATA_EXTENSIONS),
        ),
        video_360=MediaTypeConfig(
            key="video_360",
            label="360 Videos",
            destination="01_source_files/03_360_video",
            folder_format="{month}/{day}",
            extensions=set(VIDEO_360_EXTENSIONS),
            sidecar_extensions=set(VIDEO_360_METADATA_EXTENSIONS),
            detect_insta360_naming=True,
        ),
        photo=MediaTypeConfig(
            key="photo",
            label="Photos",
            destination="01_source_files/02_photo",
            folder_format="{month}/{day}/{file_type}",
            extensions=set(STANDARD_PHOTO_EXTENSIONS),
            raw_extensions=set(RAW_PHOTO_EXTENSIONS),
            sidecar_extensions=set(PHOTO_METADATA_EXTENSIONS),
        ),
    )


def validate_folder_format(fmt: str, type_key: str) -> None:
    """Ensure folder_format only uses valid placeholders and safe relative path segments."""
    if not fmt:
        return
    if fmt.startswith("/") or "\\" in fmt:
        raise ValueError(f"Invalid folder_format for types.{type_key}: must be a relative forward-slash path ({fmt!r})")
    sample = {
        "year": "2026",
        "month": "10",
        "day": "23",
        "date": "2026-10-23",
        "file_type": "JPG",
        "ext": "jpg",
    }
    try:
        rendered = fmt.format(**sample)
    except KeyError as exc:
        valid = ", ".join(f"{{{k}}}" for k in sorted(VALID_FOLDER_PLACEHOLDERS))
        raise ValueError(
            f"Unknown placeholder {exc} in folder_format for types.{type_key}. Valid placeholders: {valid}"
        ) from exc
    except ValueError as exc:
        raise ValueError(f"Malformed folder_format for types.{type_key}: {exc}") from exc

    for part in rendered.split("/"):
        if part == "..":
            raise ValueError(f"Invalid folder_format for types.{type_key}: '..' is not allowed ({fmt!r})")


def format_destination_dir(
    project_dir: Path,
    type_cfg: MediaTypeConfig,
    fpath: Path,
    shoot_dt: datetime,
) -> Path:
    """Build destination directory from type_cfg.destination and type_cfg.folder_format."""
    base = project_dir / Path(type_cfg.destination)
    fmt = type_cfg.folder_format.strip("/")
    if not fmt:
        return base

    ext_lower = fpath.suffix.lstrip(".").lower() or "file"
    rendered = fmt.format(
        year=f"{shoot_dt.year:04d}",
        month=f"{shoot_dt.month:02d}",
        day=f"{shoot_dt.day:02d}",
        date=shoot_dt.strftime("%Y-%m-%d"),
        file_type=ext_lower.upper(),
        ext=ext_lower,
    )
    parts = [p for p in rendered.split("/") if p and p not in {".", ".."}]
    return base.joinpath(*parts) if parts else base


def _format_toml_string_array(values: Sequence[str], inline_max: int = 8) -> str:
    """Format a sorted sequence of strings as a tombi-compliant TOML array."""
    ordered = sorted(values)
    if len(ordered) <= inline_max:
        inner = ", ".join(f'"{v}"' for v in ordered)
        return f"[{inner}]"
    rows = [f'  "{v}",' for v in ordered]
    return "[\n" + "\n".join(rows) + "\n]"


def render_default_toml() -> str:
    """Generate a fully commented default import_media.toml from built-in defaults."""
    cfg = default_config()
    return (
        "# shootkit · import_media configuration\n"
        "#\n"
        "# If no import_media.toml file exists, import_media.py automatically uses\n"
        "# these built-in defaults. Edit any section below to customize extensions,\n"
        "# destination folders, or folder structure formatting.\n"
        "#\n"
        "# All `destination` paths below are relative to the project folder,\n"
        "# which defaults to the directory the script is run from (or can be set\n"
        "# explicitly with `-p` / `--project <path>`).\n"
        "#\n"
        "# Available `folder_format` placeholders:\n"
        "#   {year}       4-digit shoot year (e.g. 2026)\n"
        "#   {month}      2-digit shoot month (01-12)\n"
        "#   {day}        2-digit shoot day (01-31)\n"
        "#   {date}       ISO shoot date YYYY-MM-DD (e.g. 2026-10-23)\n"
        "#   {file_type}  Uppercase file extension without dot (e.g. JPG, ARW, MP4)\n"
        "#   {ext}        Lowercase file extension without dot (e.g. jpg, arw, mp4)\n"
        "\n"
        "# General import behavior (CLI flags override these settings when passed).\n"
        "[general]\n"
        f'date_priority = "{cfg.date_priority}"  # auto | filename | metadata | earliest\n'
        f'sort_order = "{cfg.sort_order}"  # smallest | largest | date | default (bundle transfer order)\n'
        f"recursive = {'true' if cfg.recursive else 'false'}  # Search subdirectories inside source folders\n"
        f"verbose = {'true' if cfg.verbose else 'false'}  "
        "# Show destination paths per file type and detected date sources\n"
        f"scroll_lines = {cfg.scroll_lines}  # Max files shown in the live scrolling box\n"
        f'post_verify = "{cfg.post_verify}"  # none | fast | full (verify after transfer completes)\n'
        "\n"
        "# Standard video clips (cameras, drones, phones, screen recordings) and their sidecars.\n"
        "[types.video]\n"
        f'label = "{cfg.video.label}"\n'
        f'destination = "{cfg.video.destination}"\n'
        f'folder_format = "{cfg.video.folder_format}"\n'
        f"extensions = {_format_toml_string_array(list(cfg.video.extensions))}\n"
        f"sidecar_extensions = {_format_toml_string_array(list(cfg.video.sidecar_extensions))}\n"
        "\n"
        "# 360° video clips (e.g. Insta360 .insv, dual-lens clips, and LRV/INSPRJ sidecars).\n"
        "[types.video_360]\n"
        f'label = "{cfg.video_360.label}"\n'
        f'destination = "{cfg.video_360.destination}"\n'
        f'folder_format = "{cfg.video_360.folder_format}"\n'
        f"extensions = {_format_toml_string_array(list(cfg.video_360.extensions))}\n"
        "# Also route Insta360 MP4 clips (VID_YYYYMMDD_HHMMSS_00_001.mp4, PRO_VID_*)\n"
        "# and videos paired with Insta360 LRV/INSPRJ sidecars to this destination.\n"
        f"detect_insta360_naming = {'true' if cfg.video_360.detect_insta360_naming else 'false'}\n"
        f"sidecar_extensions = {_format_toml_string_array(list(cfg.video_360.sidecar_extensions))}\n"
        "\n"
        "# Still photos (standard formats + camera RAWs) and edit/metadata sidecars.\n"
        "# RAW photos are processed before JPEGs in the same folder so bare-stem .xmp\n"
        "# sidecars stay paired with the RAW file.\n"
        "[types.photo]\n"
        f'label = "{cfg.photo.label}"\n'
        f'destination = "{cfg.photo.destination}"\n'
        f'folder_format = "{cfg.photo.folder_format}"\n'
        f"extensions = {_format_toml_string_array(list(cfg.photo.extensions))}\n"
        f"raw_extensions = {_format_toml_string_array(list(cfg.photo.raw_extensions))}\n"
        f"sidecar_extensions = {_format_toml_string_array(list(cfg.photo.sidecar_extensions))}\n"
        "\n"
        "# You can also add custom file types under [types.<name>]. Example:\n"
        "# [types.audio]\n"
        '# label = "Audio"\n'
        '# destination = "01_source_files/01_audio"\n'
        '# folder_format = "{month}/{day}"\n'
        '# extensions = [".wav", ".aif", ".mp3", ".flac"]\n'
        '# sidecar_extensions = [".xml"]\n'
    )


def _require_toml_bool(val: Any, field_name: str, cfg_path: Path) -> bool:
    if not isinstance(val, bool):
        raise TypeError(
            f"Invalid {field_name} ({val!r}) in {cfg_path}: "
            f"expected a TOML boolean (true or false, without quotes), got {type(val).__name__}."
        )
    return val


def _require_toml_str(val: Any, field_name: str, cfg_path: Path, *, allow_empty: bool = True) -> str:
    if not isinstance(val, str):
        raise TypeError(
            f"Invalid {field_name} ({val!r}) in {cfg_path}: expected a string, got {type(val).__name__}."
        )
    if not allow_empty and not val.strip():
        raise ValueError(f"Invalid {field_name} in {cfg_path}: value must not be empty.")
    return val


def _require_toml_enum(enum_cls: type[_EnumT], val: Any, field_name: str, cfg_path: Path) -> _EnumT:
    raw = _require_toml_str(val, field_name, cfg_path).strip().lower()
    try:
        return enum_cls(raw)
    except ValueError as exc:
        allowed = ", ".join(sorted(m.value for m in enum_cls))
        raise ValueError(f"Invalid {field_name} {raw!r} in {cfg_path} (expected one of: {allowed}).") from exc


def load_config(explicit_path: Path | None, project_dir: Path) -> ImportConfig:
    """Load import_media.toml from --config, <project>, or script directory, falling back to defaults."""
    cfg = default_config()

    resolved_cfg: Path | None = None
    if explicit_path is not None:
        candidate = explicit_path.expanduser().resolve()
        if candidate.is_dir():
            raise ImportMediaError(
                operation="loading config file",
                src=candidate,
                reason="Path is a directory, not a TOML config file.",
                hint=f"Pass a file path such as {candidate / DEFAULT_CONFIG_NAME}.",
            )
        if not candidate.is_file():
            raise ImportMediaError(
                operation="loading config file",
                src=candidate,
                reason="Config file does not exist.",
                hint="Check the path passed to -c / --config, or run './import_media.py --init-config' to create one.",
            )
        resolved_cfg = candidate
    else:
        for candidate in (
            project_dir / DEFAULT_CONFIG_NAME,
            Path(__file__).resolve().parent / DEFAULT_CONFIG_NAME,
        ):
            if candidate.is_file():
                resolved_cfg = candidate
                break

    if resolved_cfg is None:
        return cfg

    try:
        raw_text = resolved_cfg.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ImportMediaError(
            operation="reading config file",
            src=resolved_cfg,
            reason=f"File is not valid UTF-8 text ({exc}).",
            hint="Save the config file with UTF-8 encoding, or regenerate it with '--init-config --force'.",
        ) from exc
    except OSError as exc:
        raise _os_error("reading config file", exc, src=resolved_cfg) from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ImportMediaError(
            operation="parsing TOML config file",
            src=resolved_cfg,
            reason=str(exc),
            hint="Fix the TOML syntax error, or run './import_media.py --init-config --force' to regenerate defaults.",
        ) from exc
    cfg.config_path = resolved_cfg

    general = data.get("general", {})
    if not isinstance(general, dict):
        raise TypeError(
            f"Invalid [general] section in {resolved_cfg}: expected a TOML table, got {type(general).__name__}."
        )
    if "date_priority" in general:
        cfg.date_priority = _require_toml_enum(
            DatePriority, general["date_priority"], "general.date_priority", resolved_cfg
        )
    if "sort_order" in general:
        cfg.sort_order = _require_toml_enum(SortOrder, general["sort_order"], "general.sort_order", resolved_cfg)
    if "recursive" in general:
        cfg.recursive = _require_toml_bool(general["recursive"], "general.recursive", resolved_cfg)
    if "verbose" in general:
        cfg.verbose = _require_toml_bool(general["verbose"], "general.verbose", resolved_cfg)
    if "scroll_lines" in general:
        sl = general["scroll_lines"]
        if isinstance(sl, bool) or not isinstance(sl, int) or sl < 1:
            raise ValueError(
                f"Invalid general.scroll_lines ({sl!r}) in {resolved_cfg}: expected an integer >= 1."
            )
        cfg.scroll_lines = sl
    if "post_verify" in general:
        cfg.post_verify = _require_toml_enum(
            PostVerifyMode, general["post_verify"], "general.post_verify", resolved_cfg
        )

    types_tbl = data.get("types", {})
    if not isinstance(types_tbl, dict):
        raise TypeError(
            f"Invalid [types] section in {resolved_cfg}: expected a TOML table, got {type(types_tbl).__name__}."
        )
    builtin_map = {
        "video": cfg.video,
        "video_360": cfg.video_360,
        "photo": cfg.photo,
    }
    for key, section in types_tbl.items():
        if not isinstance(section, dict):
            raise TypeError(
                f"Invalid [types.{key}] section in {resolved_cfg}: "
                f"expected a TOML table, got {type(section).__name__}."
            )
        if key in builtin_map:
            t = builtin_map[key]
            if "label" in section:
                t.label = _require_toml_str(
                    section["label"], f"types.{key}.label", resolved_cfg, allow_empty=False
                ).strip()
            if "destination" in section:
                t.destination = _require_toml_str(
                    section["destination"], f"types.{key}.destination", resolved_cfg, allow_empty=False
                ).strip("/")
            if "folder_format" in section:
                t.folder_format = _require_toml_str(
                    section["folder_format"], f"types.{key}.folder_format", resolved_cfg
                ).strip()
            if "extensions" in section:
                t.extensions = _normalize_extensions(
                    section["extensions"], field_name=f"types.{key}.extensions", cfg_path=resolved_cfg
                )
            if "raw_extensions" in section:
                t.raw_extensions = _normalize_extensions(
                    section["raw_extensions"], field_name=f"types.{key}.raw_extensions", cfg_path=resolved_cfg
                )
            if "sidecar_extensions" in section:
                t.sidecar_extensions = _normalize_extensions(
                    section["sidecar_extensions"],
                    field_name=f"types.{key}.sidecar_extensions",
                    cfg_path=resolved_cfg,
                )
            if "detect_insta360_naming" in section:
                t.detect_insta360_naming = _require_toml_bool(
                    section["detect_insta360_naming"], f"types.{key}.detect_insta360_naming", resolved_cfg
                )
        else:
            missing = [req for req in ("destination", "extensions") if req not in section]
            if missing:
                raise ValueError(
                    f"Custom type [types.{key}] in {resolved_cfg} is missing required "
                    f"key(s): {', '.join(missing)}."
                )
            label_val = (
                _require_toml_str(section["label"], f"types.{key}.label", resolved_cfg, allow_empty=False).strip()
                if "label" in section
                else key.replace("_", " ").title()
            )
            dest_val = _require_toml_str(
                section["destination"], f"types.{key}.destination", resolved_cfg, allow_empty=False
            ).strip("/")
            fmt_val = (
                _require_toml_str(section["folder_format"], f"types.{key}.folder_format", resolved_cfg).strip()
                if "folder_format" in section
                else "{month}/{day}"
            )
            extra = MediaTypeConfig(
                key=key,
                label=label_val,
                destination=dest_val,
                folder_format=fmt_val,
                extensions=_normalize_extensions(
                    section["extensions"], field_name=f"types.{key}.extensions", cfg_path=resolved_cfg
                ),
                raw_extensions=_normalize_extensions(
                    section.get("raw_extensions", []),
                    field_name=f"types.{key}.raw_extensions",
                    cfg_path=resolved_cfg,
                ),
                sidecar_extensions=_normalize_extensions(
                    section.get("sidecar_extensions", []),
                    field_name=f"types.{key}.sidecar_extensions",
                    cfg_path=resolved_cfg,
                ),
            )
            cfg.extra_types.append(extra)

    for t in cfg.all_types:
        validate_folder_format(t.folder_format, t.key)

    return cfg

MP4_EXTENSIONS: set[str] = {".mp4", ".mov", ".m4v", ".3gp", ".insv"}
MKV_EXTENSIONS: set[str] = {".mkv", ".webm"}
JPEG_EXTENSIONS: set[str] = {".jpg", ".jpeg"}
TIFF_EXIF_EXTENSIONS: set[str] = {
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
MATROSKA_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)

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

_EXIFTOOL_PATH: str | None = shutil.which("exiftool")
_FFPROBE_PATH: str | None = shutil.which("ffprobe")
_MDLS_PATH: str | None = shutil.which("mdls")
_SIPS_PATH: str | None = shutil.which("sips")


def parse_date_string(value: str, convert_utc_to_local: bool = True) -> datetime | None:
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
                dt = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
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


class DirectorySidecarIndex:
    """Per-directory O(1) cached lookup for sidecar files using a single os.scandir() per folder."""

    def __init__(self) -> None:
        # Maps directory -> (by_stem_lower, by_double_ext_prefix, sony_xmls)
        self._cache: dict[
            Path,
            tuple[dict[str, list[Path]], dict[str, list[Path]], list[Path]],
        ] = {}

    def _scan(
        self,
        directory: Path,
    ) -> tuple[dict[str, list[Path]], dict[str, list[Path]], list[Path]]:
        cached = self._cache.get(directory)
        if cached is not None:
            return cached

        by_stem: dict[str, list[Path]] = {}
        by_double_prefix: dict[str, list[Path]] = {}
        xml_files: list[Path] = []

        try:
            with os.scandir(directory) as it:
                entries = sorted(
                    (e for e in it if not e.name.startswith(".") and e.is_file()),
                    key=lambda e: e.name.lower(),
                )
        except OSError:
            result: tuple[dict[str, list[Path]], dict[str, list[Path]], list[Path]] = ({}, {}, [])
            self._cache[directory] = result
            return result

        for entry in entries:
            fpath = Path(entry.path)
            ext_lower = fpath.suffix.lower()
            if not ext_lower:
                continue
            stem_lower = fpath.stem.lower()
            by_stem.setdefault(stem_lower, []).append(fpath)
            # Double-extension sidecars like 'clip.mp4.xmp' have stem 'clip.mp4'
            if "." in stem_lower:
                by_double_prefix.setdefault(stem_lower, []).append(fpath)
            if ext_lower == ".xml":
                xml_files.append(fpath)

        result = (by_stem, by_double_prefix, xml_files)
        self._cache[directory] = result
        return result

    def find_video_sidecars(
        self,
        video_path: Path,
        sibling_photo_stems: set[str],
        allowed_extensions: set[str],
    ) -> list[Path]:
        """Find metadata/sidecar files associated with video_path in O(1) amortized time."""
        if not allowed_extensions:
            return []
        by_stem, by_double_prefix, xml_files = self._scan(video_path.parent)
        stem = video_path.stem
        stem_lower = stem.lower()
        name_lower = video_path.name.lower()

        matches: list[Path] = []
        seen: set[Path] = {video_path}

        def add_if_valid(cand: Path) -> None:
            if cand not in seen and cand.suffix.lower() in allowed_extensions:
                seen.add(cand)
                matches.append(cand)

        # 1. Exact stem match (let sibling photo claim Live Photo .aae/.xmp edit sidecars)
        for cand in by_stem.get(stem_lower, ()):
            ext_lower = cand.suffix.lower()
            if ext_lower in {".aae", ".xmp"} and stem_lower in sibling_photo_stems:
                continue
            add_if_valid(cand)

        # 2. Double extension (e.g. video1.mp4.xmp, video1.mp4.xml)
        for cand in by_double_prefix.get(name_lower, ()):
            add_if_valid(cand)

        # 3. Sony XAVC/Alpha sidecar (e.g. C0001.MP4 -> C0001M01.XML)
        if ".xml" in allowed_extensions and xml_files:
            sony_xml_re = re.compile(r"^" + re.escape(stem) + r"M\d+$", re.IGNORECASE)
            for cand in xml_files:
                if sony_xml_re.match(cand.stem):
                    add_if_valid(cand)

        # 4. GoPro sidecar (e.g. GX010123.MP4 -> GL010123.LRV / GL010123.THM)
        gopro_match = GOPRO_STEM_RE.match(stem)
        if gopro_match:
            gopro_lrv_stem = f"gl{gopro_match.group(1)}".lower()
            for cand in by_stem.get(gopro_lrv_stem, ()):
                if cand.suffix.lower() in {".lrv", ".thm"}:
                    add_if_valid(cand)

        # 5. Insta360 LRV sidecar (e.g. VID_..._00_001.insv -> LRV_..._01_001.lrv)
        if ".lrv" in allowed_extensions:
            insta_lrv_stems: set[str] = set()
            insta_clip_match = INSTA360_CLIP_RE.match(stem)
            if insta_clip_match:
                prefix = (insta_clip_match.group("prefix") or "").lower()
                date_part = insta_clip_match.group("date")
                time_part = insta_clip_match.group("time")
                lens_part = insta_clip_match.group("lens")
                seq_part = insta_clip_match.group("seq")
                rest_part = insta_clip_match.group("rest").lower()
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

            for lrv_stem in insta_lrv_stems:
                for cand in by_stem.get(lrv_stem, ()):
                    if cand.suffix.lower() == ".lrv":
                        add_if_valid(cand)

        matches.sort(key=lambda p: p.name.lower())
        return matches

    def find_photo_sidecars(
        self,
        photo_path: Path,
        allowed_extensions: set[str],
    ) -> list[Path]:
        """Find metadata/edit sidecar files (XMP, AAE, etc.) in O(1) amortized time."""
        if not allowed_extensions:
            return []
        by_stem, by_double_prefix, _ = self._scan(photo_path.parent)
        stem_lower = photo_path.stem.lower()
        name_lower = photo_path.name.lower()

        matches: list[Path] = []
        seen: set[Path] = {photo_path}
        for cand in (*by_stem.get(stem_lower, ()), *by_double_prefix.get(name_lower, ())):
            if cand not in seen and cand.suffix.lower() in allowed_extensions:
                seen.add(cand)
                matches.append(cand)

        matches.sort(key=lambda p: p.name.lower())
        return matches


def find_video_sidecars(
    video_path: Path,
    sibling_photo_stems: set[str],
    allowed_extensions: set[str] | None = None,
    sidecar_index: DirectorySidecarIndex | None = None,
) -> list[Path]:
    """Find metadata/sidecar files in the same directory associated with video_path."""
    exts = allowed_extensions if allowed_extensions is not None else VIDEO_METADATA_EXTENSIONS
    idx = sidecar_index if sidecar_index is not None else DirectorySidecarIndex()
    return idx.find_video_sidecars(video_path, sibling_photo_stems, exts)


def find_photo_sidecars(
    photo_path: Path,
    allowed_extensions: set[str] | None = None,
    sidecar_index: DirectorySidecarIndex | None = None,
) -> list[Path]:
    """Find metadata/edit sidecar files (XMP, AAE, etc.) in the same directory as photo_path."""
    exts = allowed_extensions if allowed_extensions is not None else PHOTO_METADATA_EXTENSIONS
    idx = sidecar_index if sidecar_index is not None else DirectorySidecarIndex()
    return idx.find_photo_sidecars(photo_path, exts)


def is_insta360_video(
    video_path: Path,
    sidecars: Sequence[Path],
    video_360_cfg: MediaTypeConfig | None = None,
) -> bool:
    """Return True if video_path should route to the 360 video destination."""
    exts_360 = video_360_cfg.extensions if video_360_cfg is not None else VIDEO_360_EXTENSIONS
    detect_naming = video_360_cfg.detect_insta360_naming if video_360_cfg is not None else True

    if video_path.suffix.lower() in exts_360:
        return True
    if not detect_naming:
        return False
    if INSTA360_CLIP_RE.match(video_path.stem):
        return True
    for sidecar in sidecars:
        ext = sidecar.suffix.lower()
        stem_lower = sidecar.stem.lower()
        if ext == ".insprj":
            return True
        if ext == ".lrv" and stem_lower.startswith(("lrv_", "pro_lrv_")):
            return True
    return False


def extract_date_from_xml(sidecars: Sequence[Path]) -> tuple[datetime, str] | None:
    """Extract shoot date from associated camera XML or XMP sidecars."""
    priority_tags = {
        "creationdate": 0,
        "datetimeoriginal": 0,
        "datecreated": 1,
        "createdate": 2,
        "recorddate": 3,
        "shootdate": 4,
    }
    best: tuple[int, datetime, str] | None = None

    for path in sidecars:
        if path.suffix.lower() not in {".xml", ".xmp"}:
            continue
        try:
            tree = ET.parse(path)
            root = tree.getroot()
        except (ET.ParseError, OSError):
            continue

        source_label = f"sidecar:{path.name}"
        for elem in root.iter():
            tag_candidates: list[tuple[str, str]] = [
                (elem.tag.split("}", 1)[-1].lower(), elem.attrib.get("value") or elem.text or ""),
                *((k.split("}", 1)[-1].lower(), v) for k, v in elem.attrib.items()),
            ]
            for local_name, raw in tag_candidates:
                rank = priority_tags.get(local_name)
                if rank is None:
                    continue
                dt = parse_date_string(raw)
                if dt and (best is None or rank < best[0]):
                    best = (rank, dt, source_label)
                    if rank == 0:
                        return dt, source_label

    return (best[1], best[2]) if best else None


def _parse_tiff_exif(f: BinaryIO, tiff_start: int, file_size: int) -> datetime | None:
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

    def read_ifd(ifd_rel_offset: int) -> dict[int, tuple[int, int, bytes]]:
        entries: dict[int, tuple[int, int, bytes]] = {}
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

    def read_ascii(entry: tuple[int, int, bytes]) -> str | None:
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


def extract_date_from_photo_exif(photo_path: Path) -> tuple[datetime, str] | None:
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


def _iter_mp4_boxes(f: BinaryIO, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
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


def _parse_qt_data_box_text(f: BinaryIO, start: int, end: int) -> str | None:
    """Read UTF-8 text from an ilst item containing a 'data' child box."""
    for box_type, p_start, p_end in _iter_mp4_boxes(f, start, end):
        if box_type == b"data" and p_end - p_start > 8:
            f.seek(p_start + 8)
            raw = f.read(min(p_end - p_start - 8, 256))
            return raw.decode("utf-8", errors="ignore").strip("\x00 ")
    return None


def _parse_qt_meta_creationdate(f: BinaryIO, meta_start: int, meta_end: int) -> datetime | None:
    """Parse com.apple.quicktime.creationdate or ©day from a QuickTime/MP4 meta box."""
    if meta_end - meta_start < 12:
        return None

    f.seek(meta_start)
    peek = f.read(8)
    child_start = meta_start if peek[4:8] in {b"hdlr", b"keys", b"ilst"} else meta_start + 4

    keys_map: dict[int, str] = {}
    ilst_range: tuple[int, int] | None = None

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

    day_dt: datetime | None = None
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


def extract_date_from_mp4(video_path: Path) -> tuple[datetime, str] | None:
    """Extract shoot date from MP4/MOV/M4V/INSV container metadata without external tools."""
    try:
        file_size = video_path.stat().st_size
        with video_path.open("rb") as f:
            moov_range: tuple[int, int] | None = None
            for box_type, p_start, p_end in _iter_mp4_boxes(f, 0, file_size):
                if box_type == b"moov":
                    moov_range = (p_start, p_end)
                    break

            if not moov_range:
                return None

            mvhd_dt: datetime | None = None
            udta_dt: datetime | None = None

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
                            candidate = datetime.fromtimestamp(unix_ts, tz=UTC).astimezone()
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


def _read_ebml_vint(f: BinaryIO, keep_marker: bool) -> tuple[int, int, bool] | None:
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


def _iter_ebml_elements(
    f: BinaryIO,
    start: int,
    end: int,
    max_steps: int = 500,
) -> Iterator[tuple[int, int, int, bool]]:
    """Yield (element_id, payload_start, elem_end, is_unknown_size) for EBML child elements."""
    pos = start
    steps = 0
    while pos < end and steps < max_steps:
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
        elem_end = end if is_unknown else min(payload_start + esize, end)
        yield eid, payload_start, elem_end, is_unknown
        if is_unknown or elem_end <= pos:
            break
        pos = elem_end


def extract_date_from_mkv(video_path: Path) -> tuple[datetime, str] | None:
    """Extract DateUTC from MKV/WebM Matroska Segment -> Info without external tools."""
    try:
        file_size = video_path.stat().st_size
        with video_path.open("rb") as f:
            seg_range: tuple[int, int] | None = None
            for eid, payload_start, elem_end, _ in _iter_ebml_elements(f, 0, file_size):
                if eid == 0x18538067:  # Segment
                    seg_range = (payload_start, elem_end)
                    break
            if seg_range is None:
                return None

            for eid, payload_start, elem_end, _ in _iter_ebml_elements(f, seg_range[0], seg_range[1]):
                if eid != 0x1549A966:  # Info
                    continue
                for ieid, ipayload, iend, iunknown in _iter_ebml_elements(f, payload_start, elem_end):
                    iesize = iend - ipayload
                    if ieid == 0x4461 and not iunknown and 1 <= iesize <= 8:  # DateUTC
                        f.seek(ipayload)
                        raw = f.read(iesize)
                        if len(raw) == iesize:
                            ns = int.from_bytes(raw, byteorder="big", signed=True)
                            dt = (MATROSKA_EPOCH + timedelta(microseconds=ns / 1000.0)).astimezone()
                            if 1990 <= dt.year <= 2100:
                                return dt, "mkv:DateUTC"
                break
    except (OSError, OverflowError, ValueError):
        return None
    return None


def extract_date_from_external_tools(media_path: Path, is_photo: bool = False) -> tuple[datetime, str] | None:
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
                check=False,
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
                check=False,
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
                check=False,
            )
            for line in proc.stdout.splitlines():
                dt = parse_date_string(line)
                if dt:
                    return dt, "ffprobe"
        except (OSError, subprocess.SubprocessError):
            pass

    return None


def extract_date_from_mdls(media_path: Path) -> tuple[datetime, str] | None:
    """Query macOS Spotlight kMDItemContentCreationDate (note: may reflect file birthtime)."""
    if not _MDLS_PATH:
        return None
    try:
        proc = subprocess.run(
            [_MDLS_PATH, "-raw", "-name", "kMDItemContentCreationDate", str(media_path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        raw = proc.stdout.strip()
        if raw and raw != "(null)":
            dt = parse_date_string(raw)
            if dt:
                return dt, "mdls"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def extract_date_from_filename(path: Path) -> tuple[datetime, str] | None:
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


def extract_date_from_filesystem(path: Path) -> tuple[datetime, str]:
    """Final fallback: earliest valid filesystem timestamp (birthtime vs mtime)."""
    st = path.stat()
    mtime = st.st_mtime
    birthtime = getattr(st, "st_birthtime", None)
    if birthtime and 0 < birthtime < mtime:
        return datetime.fromtimestamp(birthtime).astimezone(), "fs:birthtime"
    return datetime.fromtimestamp(mtime).astimezone(), "fs:mtime"


def choose_shoot_date(
    media_path: Path,
    embedded: tuple[datetime, str] | None,
    date_priority: DatePriority = DatePriority.AUTO,
    filename_date: tuple[datetime, str] | None = None,
) -> tuple[datetime, str]:
    """Combine embedded metadata, filename date, mdls, and filesystem created/modified time."""
    if filename_date is None:
        filename_date = extract_date_from_filename(media_path)

    if date_priority is DatePriority.FILENAME:
        return filename_date or embedded or extract_date_from_mdls(media_path) or extract_date_from_filesystem(
            media_path
        )

    if date_priority is DatePriority.METADATA:
        return embedded or filename_date or extract_date_from_mdls(media_path) or extract_date_from_filesystem(
            media_path
        )

    if date_priority is DatePriority.EARLIEST:
        candidates: list[tuple[datetime, str]] = [
            c
            for c in (embedded, filename_date, extract_date_from_mdls(media_path))
            if c is not None
        ]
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
        return filename_date if day_diff > 1 else embedded
    return embedded or filename_date or extract_date_from_mdls(media_path) or extract_date_from_filesystem(media_path)


def get_video_shoot_date(
    video_path: Path,
    sidecars: Sequence[Path],
    date_priority: DatePriority = DatePriority.AUTO,
) -> tuple[datetime, str]:
    """Determine when a video was shot using metadata, filename date, and created time."""
    filename_date = extract_date_from_filename(video_path)
    if date_priority is DatePriority.FILENAME and filename_date is not None:
        return filename_date

    embedded: tuple[datetime, str] | None = extract_date_from_xml(sidecars)
    if not embedded:
        ext = video_path.suffix.lower()
        if ext in MP4_EXTENSIONS:
            embedded = extract_date_from_mp4(video_path)
        elif ext in MKV_EXTENSIONS:
            embedded = extract_date_from_mkv(video_path)
    if not embedded:
        embedded = extract_date_from_external_tools(video_path, is_photo=False)

    return choose_shoot_date(video_path, embedded, date_priority=date_priority, filename_date=filename_date)


def get_photo_shoot_date(
    photo_path: Path,
    sidecars: Sequence[Path],
    date_priority: DatePriority = DatePriority.AUTO,
) -> tuple[datetime, str]:
    """Determine when a photo was shot using EXIF/metadata, filename date, and created time."""
    filename_date = extract_date_from_filename(photo_path)
    if date_priority is DatePriority.FILENAME and filename_date is not None:
        return filename_date

    embedded: tuple[datetime, str] | None = extract_date_from_photo_exif(photo_path)
    if not embedded:
        embedded = extract_date_from_xml(sidecars)
    if not embedded:
        embedded = extract_date_from_external_tools(photo_path, is_photo=True)

    return choose_shoot_date(photo_path, embedded, date_priority=date_priority, filename_date=filename_date)


HASH_CHUNK_SIZE = 1024 * 1024
VERIFY_CHUNK_SIZE = 64 * 1024


def hash_file_blake2b(
    path: Path,
    *,
    max_bytes: int | None = None,
    on_chunk: Callable[[int], None] | None = None,
) -> str:
    """Compute a BLAKE2b hex digest of a file (or its first max_bytes bytes)."""
    hasher = hashlib.blake2b()
    remaining = max_bytes
    with path.open("rb") as fh:
        while True:
            step = HASH_CHUNK_SIZE if remaining is None else min(HASH_CHUNK_SIZE, remaining)
            if step <= 0:
                break
            buf = fh.read(step)
            if not buf:
                break
            hasher.update(buf)
            if on_chunk is not None:
                on_chunk(len(buf))
            if remaining is not None:
                remaining -= len(buf)
    return hasher.hexdigest()


@dataclass
class ManifestEntry:
    src_path: str
    src_size: int
    src_mtime_ns: int
    dest_rel: str
    blake2b: str | None
    type_key: str
    category: str
    ext: str
    shoot_date: str
    date_source: str
    date_priority: str
    is_primary: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "src_path": self.src_path,
            "src_size": self.src_size,
            "src_mtime_ns": self.src_mtime_ns,
            "blake2b": self.blake2b,
            "type_key": self.type_key,
            "category": self.category,
            "ext": self.ext,
            "shoot_date": self.shoot_date,
            "date_source": self.date_source,
            "date_priority": self.date_priority,
            "is_primary": self.is_primary,
        }

    @classmethod
    def from_dict(cls, dest_rel: str, data: dict[str, Any]) -> ManifestEntry | None:
        try:
            src_path = str(data["src_path"])
            src_size = int(data["src_size"])
            src_mtime_ns = int(data["src_mtime_ns"])
            blake2b_raw = data.get("blake2b")
            blake2b = str(blake2b_raw) if isinstance(blake2b_raw, str) and blake2b_raw else None
            type_key = str(data.get("type_key", ""))
            category = str(data.get("category", "Metadata"))
            ext = str(data.get("ext", "FILE"))
            shoot_date = str(data.get("shoot_date", ""))
            date_source = str(data.get("date_source", "manifest"))
            date_priority = str(data.get("date_priority", "auto"))
            is_primary = bool(data.get("is_primary", True))
        except (KeyError, TypeError, ValueError):
            return None
        if src_size < 0 or not dest_rel or not src_path:
            return None
        return cls(
            src_path=src_path,
            src_size=src_size,
            src_mtime_ns=src_mtime_ns,
            dest_rel=dest_rel,
            blake2b=blake2b,
            type_key=type_key,
            category=category,
            ext=ext,
            shoot_date=shoot_date,
            date_source=date_source,
            date_priority=date_priority,
            is_primary=is_primary,
        )


class TransferManifest:
    """Crash-safe per-file transfer manifest stored at <project>/.import_media_manifest.json.

    Keyed by destination relative path (`dest_rel`) so multiple transfers from reused SD card
    mount paths (e.g. /Volumes/Untitled) never overwrite each other's manifest records, with
    an in-memory index by source path for O(1) fast-restart lookups.
    """

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self.path = project_dir / MANIFEST_FILENAME
        self.entries: dict[str, ManifestEntry] = {}
        self._by_src: dict[str, dict[str, ManifestEntry]] = {}
        self.loaded_from_disk = False
        self._dirty_count = 0
        self._last_save = time.monotonic()

    def _index(self, entry: ManifestEntry) -> None:
        prev = self.entries.get(entry.dest_rel)
        if prev is not None and prev.src_path != entry.src_path:
            old_bucket = self._by_src.get(prev.src_path)
            if old_bucket is not None:
                old_bucket.pop(entry.dest_rel, None)
                if not old_bucket:
                    self._by_src.pop(prev.src_path, None)
        self.entries[entry.dest_rel] = entry
        self._by_src.setdefault(entry.src_path, {})[entry.dest_rel] = entry

    @classmethod
    def load(cls, project_dir: Path, warnings: list[str] | None = None) -> TransferManifest:
        manifest = cls(project_dir)
        if not manifest.path.is_file():
            return manifest
        try:
            raw = json.loads(manifest.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            if warnings is not None:
                warnings.append(f"Could not read manifest {manifest.path}: {exc} (continuing without cached manifest)")
            return manifest
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
            if warnings is not None:
                warnings.append(f"Invalid manifest format in {manifest.path} (continuing without cached manifest)")
            return manifest
        for dest_rel, item in raw["entries"].items():
            if not isinstance(dest_rel, str) or not isinstance(item, dict):
                continue
            entry = ManifestEntry.from_dict(dest_rel, item)
            if entry is not None:
                manifest._index(entry)
        manifest.loaded_from_disk = True
        return manifest

    def get_by_dest(self, dest_rel: str) -> ManifestEntry | None:
        return self.entries.get(dest_rel)

    def find_by_source(self, src: Path, src_size: int, src_mtime_ns: int) -> list[ManifestEntry]:
        bucket = self._by_src.get(str(src))
        if not bucket:
            return []
        return [e for e in bucket.values() if e.src_size == src_size and e.src_mtime_ns == src_mtime_ns]

    def record(self, entry: ManifestEntry) -> None:
        existing = self.entries.get(entry.dest_rel)
        if (
            existing is not None
            and entry.blake2b is None
            and existing.blake2b is not None
            and existing.src_size == entry.src_size
        ):
            entry.blake2b = existing.blake2b
        self._index(entry)
        self._dirty_count += 1
        now = time.monotonic()
        if self._dirty_count >= 25 or (now - self._last_save) >= 2.0:
            self.save()

    def save(self, *, force: bool = False, warnings: list[str] | None = None) -> None:
        if not force and self._dirty_count == 0:
            return
        payload = {
            "version": MANIFEST_VERSION,
            "hash_algorithm": "blake2b",
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
        }
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, self.path)
            self._dirty_count = 0
            self._last_save = time.monotonic()
        except OSError as exc:
            with contextlib.suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink()
            if warnings is not None:
                warnings.append(f"Could not save manifest {self.path}: {_format_errno(exc)}")


def get_part_path(dest_path: Path) -> Path:
    """Return the hidden staging path used for atomic, resumable transfers."""
    return dest_path.with_name(f".{dest_path.name}.part")


def verify_prefix_match(
    src: Path,
    candidate: Path,
    length: int,
    src_size: int | None = None,
    cand_size: int | None = None,
) -> bool:
    """Verify that the first `length` bytes of candidate match src.

    Compares 100% of bytes for lengths <= 192 KB, and head + middle + tail 64 KB windows
    for larger files so resuming multi-GB footage stays fast while detecting mismatches
    or torn writes at the interruption point.
    """
    if length < 0:
        return False
    if length == 0:
        return True
    try:
        actual_src = src.stat().st_size if src_size is None else src_size
        actual_cand = candidate.stat().st_size if cand_size is None else cand_size
        if actual_src < length or actual_cand < length:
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


def files_are_identical(
    path_a: Path,
    path_b: Path,
    size_a: int | None = None,
    size_b: int | None = None,
) -> bool:
    """Check whether two files have identical size and matching content fingerprint."""
    try:
        actual_a = path_a.stat().st_size if size_a is None else size_a
        actual_b = path_b.stat().st_size if size_b is None else size_b
    except OSError:
        return False
    if actual_a != actual_b:
        return False
    return verify_prefix_match(path_a, path_b, actual_a, src_size=actual_a, cand_size=actual_b)


@dataclass
class TransferResolution:
    dest_path: Path
    action: TransferAction
    resume_offset: int = 0
    promote_existing: bool = False  # True when resuming a truncated file sitting at dest_path
    renamed: bool = False
    overwrites: bool = False


def _safe_file_size(path: Path) -> int | None:
    """Return file size in bytes, or None if path does not exist or cannot be stat'd."""
    try:
        return path.stat().st_size
    except OSError:
        return None


def resolve_destination_path(
    src: Path,
    dest_dir: Path,
    force: bool = False,
    src_size: int | None = None,
) -> TransferResolution:
    """Determine destination path and transfer action (copy, skip, resume, rename, or force)."""
    actual_src_size = src_size if src_size is not None else (_safe_file_size(src) or 0)

    if force:
        candidate = dest_dir / src.name
        return TransferResolution(
            dest_path=candidate,
            action=TransferAction.FORCE,
            resume_offset=0,
            overwrites=candidate.exists() or get_part_path(candidate).exists(),
        )

    counter = 0
    while True:
        name = src.name if counter == 0 else f"{src.stem}_{counter}{src.suffix}"
        candidate = dest_dir / name
        part_path = get_part_path(candidate)
        is_renamed = counter > 0

        cand_size = _safe_file_size(candidate)
        if cand_size is not None:
            if files_are_identical(src, candidate, size_a=actual_src_size, size_b=cand_size):
                return TransferResolution(dest_path=candidate, action=TransferAction.SKIP, renamed=is_renamed)

            # Check if candidate is a truncated/partial copy of src (e.g. from an interrupted non-.part copy)
            if 0 < cand_size < actual_src_size and verify_prefix_match(
                src,
                candidate,
                cand_size,
                src_size=actual_src_size,
                cand_size=cand_size,
            ):
                return TransferResolution(
                    dest_path=candidate,
                    action=TransferAction.RESUME,
                    resume_offset=cand_size,
                    promote_existing=True,
                    renamed=is_renamed,
                )

            counter += 1
            continue

        # Destination does not exist yet; check for a resumable .part staging file
        part_size = _safe_file_size(part_path)
        if (
            part_size is not None
            and 0 < part_size <= actual_src_size
            and verify_prefix_match(src, part_path, part_size, src_size=actual_src_size, cand_size=part_size)
        ):
            return TransferResolution(
                dest_path=candidate,
                action=TransferAction.RESUME,
                resume_offset=part_size,
                promote_existing=False,
                renamed=is_renamed,
            )

        return TransferResolution(
            dest_path=candidate,
            action=TransferAction.RENAME if is_renamed else TransferAction.COPY,
            resume_offset=0,
            renamed=is_renamed,
        )


def discover_media(
    source_dir: Path,
    exclude_dirs: Sequence[Path],
    recursive: bool,
    config: ImportConfig,
    include_videos: bool,
    include_photos: bool,
    include_extras: bool,
    on_progress: Callable[[int, int, int, int, str], None] | None = None,
    warnings: list[str] | None = None,
) -> tuple[list[Path], list[Path], dict[str, list[Path]]]:
    """Find configured media files under source_dir while skipping hidden files and exclude_dirs."""
    videos: list[Path] = []
    photos: list[Path] = []
    extras: dict[str, list[Path]] = {t.key: [] for t in config.extra_types}
    extra_count = 0

    video_exts = config.all_video_extensions
    photo_exts = config.photo.all_extensions

    source_resolved = source_dir.resolve()
    excluded_resolved = [d.resolve() for d in exclude_dirs]
    dirs_scanned = 0

    def classify_file(fpath: Path) -> None:
        nonlocal extra_count
        ext = fpath.suffix.lower()
        if include_videos and ext in video_exts:
            videos.append(fpath)
        elif include_photos and ext in photo_exts:
            photos.append(fpath)
        elif include_extras:
            for extra_cfg in config.extra_types:
                if ext in extra_cfg.all_extensions:
                    extras[extra_cfg.key].append(fpath)
                    extra_count += 1
                    break

    if not recursive:
        dirs_scanned = 1
        if on_progress:
            on_progress(dirs_scanned, len(videos), len(photos), extra_count, source_resolved.name)
        try:
            entries = sorted(source_resolved.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            raise _os_error("scanning source folder", exc, src=source_resolved) from exc
        for idx, entry in enumerate(entries, 1):
            if entry.is_file() and not entry.name.startswith("."):
                classify_file(entry)
            if on_progress and idx % 25 == 0:
                on_progress(dirs_scanned, len(videos), len(photos), extra_count, source_resolved.name)
        return videos, photos, extras

    # Fail fast with a clear error if the top-level source directory itself cannot be read
    try:
        with os.scandir(source_resolved):
            pass
    except OSError as exc:
        raise _os_error("scanning source folder", exc, src=source_resolved) from exc

    def _on_walk_error(exc: OSError) -> None:
        if warnings is not None:
            err_path = exc.filename or str(source_resolved)
            warnings.append(f"Skipped unreadable folder {err_path}: {_format_errno(exc)}")

    for root, dirs, files in os.walk(source_resolved, followlinks=False, onerror=_on_walk_error):
        root_path = Path(root)
        dirs_scanned += 1
        try:
            rel_dir = str(root_path.relative_to(source_resolved))
            display_dir = source_resolved.name if rel_dir == "." else rel_dir
        except ValueError:
            display_dir = root_path.name

        if on_progress:
            on_progress(dirs_scanned, len(videos), len(photos), extra_count, display_dir)

        kept_dirs: list[str] = []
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
                on_progress(dirs_scanned, len(videos), len(photos), extra_count, display_dir)

    return videos, photos, extras


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="./import_media.py",
        description=(
            "Copy videos, Insta360 360° videos, photos, and their associated metadata "
            "into <project> according to import_media.toml."
        ),
    )
    parser.add_argument(
        "sources",
        nargs="*",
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
        "-c",
        "--config",
        type=Path,
        default=None,
        help="Path to TOML config file (default: <project>/import_media.toml; falls back to defaults if absent).",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Generate a commented default import_media.toml (at --config or <project>/import_media.toml) and exit.",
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
    verify_group = parser.add_mutually_exclusive_group()
    verify_group.add_argument(
        "--verify",
        action="store_true",
        help="Verify all files are completely transferred (presence, exact size, no .part files) and exit.",
    )
    verify_group.add_argument(
        "--verify-full",
        action="store_true",
        help="Verify all transferred files with full BLAKE2b checksums and exit.",
    )
    verify_group.add_argument(
        "--remove-orphans",
        action="store_true",
        help="Remove orphaned .part staging files from project destination folders (supports --dry-run) and exit.",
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
        type=DatePriority,
        choices=tuple(DatePriority),
        default=None,
        help=(
            "Override date_priority from config: 'auto', 'filename', 'metadata', or 'earliest'."
        ),
    )
    parser.add_argument(
        "--sort",
        type=SortOrder,
        choices=tuple(SortOrder),
        default=None,
        help=(
            "Transfer order for media bundles (primary + sidecars), overriding sort_order from config "
            "(default: 'smallest')."
        ),
    )
    parser.add_argument(
        "--scroll-lines",
        type=int,
        default=None,
        help="Max files shown in the live scrolling box, overriding scroll_lines from config (default: 10).",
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
        help="Show destination paths per file type and how each file's shoot date was detected.",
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
    type_key: str = ""
    src_mtime_ns: int = 0
    manifest_dest: Path | None = None
    manifest_blake2b: str | None = None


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
    secs = max(0, round(seconds))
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

    out: list[str] = []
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


def _make_writable(path: Path) -> None:
    """Best-effort clear of user-immutable/append BSD flags and read-only bits on a destination/staging file."""
    try:
        st = path.stat()
    except OSError:
        return

    chflags = getattr(os, "chflags", None)
    if callable(chflags):
        lock_mask = int(getattr(stat, "UF_IMMUTABLE", 0)) | int(getattr(stat, "UF_APPEND", 0))
        st_flags = int(getattr(st, "st_flags", 0))
        if lock_mask and (st_flags & lock_mask):
            with contextlib.suppress(OSError):
                chflags(path, st_flags & ~lock_mask)

    mode = stat.S_IMODE(st.st_mode)
    if not (mode & stat.S_IWUSR):
        with contextlib.suppress(OSError):
            os.chmod(path, mode | stat.S_IWUSR)


def _preserve_file_metadata(src: Path, dst: Path) -> None:
    """Best-effort preservation of timestamps and mode bits without copying BSD lock flags (e.g. uchg).

    Avoids shutil.copystat() copying UF_IMMUTABLE from SMB/NAS read-only files onto staging .part
    files (which breaks os.replace and resumes) and avoids aborting transfers when external/exFAT/SMB
    volumes reject utime or chmod.
    """
    try:
        st = src.stat()
    except OSError:
        return

    with contextlib.suppress(OSError):
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))

    with contextlib.suppress(OSError):
        os.chmod(dst, stat.S_IMODE(st.st_mode) | stat.S_IWUSR)


def copy_file_with_progress(
    src: Path,
    dst: Path,
    on_chunk: Callable[[int], None],
    resume_offset: int = 0,
    promote_existing: bool = False,
) -> str:
    """Copy src to dst via an atomic .part staging file with byte-level resume and inline BLAKE2b hashing.

    If interrupted (e.g. Ctrl+C or disconnected drive), the partial .part file is kept
    so a subsequent run resumes from the last written byte. Returns the full-file BLAKE2b hex digest.
    """
    chunk_size = 1024 * 1024
    part_path = get_part_path(dst)
    try:
        src_size = src.stat().st_size
    except OSError as exc:
        raise _os_error("reading source file metadata", exc, src=src, dst=dst) from exc

    if promote_existing and dst.exists():
        _make_writable(dst)
        try:
            os.replace(dst, part_path)
        except OSError as exc:
            raise _os_error(
                "staging existing partial destination file for resume",
                exc,
                src=src,
                dst=dst,
                staging=part_path,
            ) from exc

    if part_path.exists():
        _make_writable(part_path)

    try:
        if resume_offset > 0 and resume_offset >= src_size and part_path.exists():
            # Already fully copied into .part prior to atomic rename
            try:
                digest = hash_file_blake2b(part_path, max_bytes=src_size)
            except OSError as exc:
                raise _os_error(
                    "hashing resumed staging file",
                    exc,
                    src=src,
                    dst=dst,
                    staging=part_path,
                ) from exc
            _preserve_file_metadata(src, part_path)
            if dst.exists():
                _make_writable(dst)
            try:
                os.replace(part_path, dst)
            except OSError as exc:
                raise _os_error(
                    "finalizing resumed destination file",
                    exc,
                    src=src,
                    dst=dst,
                    staging=part_path,
                ) from exc
            return digest

        is_resuming = resume_offset > 0 and part_path.exists()
        open_mode = "r+b" if is_resuming else "wb"
        bytes_written = resume_offset if is_resuming else 0
        hasher = hashlib.blake2b()

        if is_resuming:
            try:
                with part_path.open("rb") as fprev:
                    rem = resume_offset
                    while rem > 0:
                        prev_buf = fprev.read(min(chunk_size, rem))
                        if not prev_buf:
                            break
                        hasher.update(prev_buf)
                        rem -= len(prev_buf)
            except OSError as exc:
                raise _os_error(
                    f"hashing existing staging prefix ({format_bytes(resume_offset)})",
                    exc,
                    src=src,
                    dst=dst,
                    staging=part_path,
                ) from exc

        try:
            fsrc = src.open("rb")
        except OSError as exc:
            raise _os_error("opening source file for reading", exc, src=src, dst=dst) from exc

        with fsrc:
            try:
                fdst = part_path.open(open_mode)
            except OSError as exc:
                raise _os_error(
                    "opening staging file for writing",
                    exc,
                    src=src,
                    dst=dst,
                    staging=part_path,
                ) from exc

            with fdst:
                if is_resuming:
                    try:
                        fsrc.seek(resume_offset)
                    except OSError as exc:
                        raise _os_error(
                            f"seeking source file to resume offset {format_bytes(resume_offset)}",
                            exc,
                            src=src,
                            dst=dst,
                            staging=part_path,
                        ) from exc
                    try:
                        fdst.seek(resume_offset)
                        fdst.truncate(resume_offset)
                    except OSError as exc:
                        raise _os_error(
                            f"preparing staging file at resume offset {format_bytes(resume_offset)}",
                            exc,
                            src=src,
                            dst=dst,
                            staging=part_path,
                        ) from exc

                while True:
                    try:
                        buf = fsrc.read(chunk_size)
                    except OSError as exc:
                        raise _os_error(
                            f"reading source file at offset {format_bytes(bytes_written)}",
                            exc,
                            src=src,
                            dst=dst,
                            staging=part_path,
                        ) from exc
                    if not buf:
                        break
                    hasher.update(buf)
                    try:
                        fdst.write(buf)
                    except OSError as exc:
                        raise _os_error(
                            f"writing staging file at offset {format_bytes(bytes_written)}",
                            exc,
                            src=src,
                            dst=dst,
                            staging=part_path,
                        ) from exc
                    bytes_written += len(buf)
                    on_chunk(len(buf))

        _preserve_file_metadata(src, part_path)
        if dst.exists():
            _make_writable(dst)
        try:
            os.replace(part_path, dst)
        except OSError as exc:
            raise _os_error(
                "finalizing destination file",
                exc,
                src=src,
                dst=dst,
                staging=part_path,
            ) from exc
        return hasher.hexdigest()
    except BaseException:
        # Keep non-empty .part files so the next run can resume; remove empty 0-byte .part files
        with contextlib.suppress(OSError):
            if part_path.exists() and part_path.stat().st_size == 0:
                part_path.unlink()
        raise


def move_file_with_progress(
    src: Path,
    dst: Path,
    size: int,
    on_chunk: Callable[[int], None],
    resume_offset: int = 0,
    promote_existing: bool = False,
) -> str | None:
    """Move src to dst, falling back to resumable atomic copy + delete across devices."""
    if resume_offset == 0 and not promote_existing:
        try:
            os.replace(src, dst)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise _os_error("moving file to destination", exc, src=src, dst=dst) from exc
        else:
            on_chunk(size)
            return None
    digest = copy_file_with_progress(
        src,
        dst,
        on_chunk,
        resume_offset=resume_offset,
        promote_existing=promote_existing,
    )
    try:
        src.unlink()
    except OSError as exc:
        raise _os_error(
            "removing source file after copy (--move)",
            exc,
            src=src,
            dst=dst,
            hint=(
                "The file was copied to the destination, but the original source file could not be "
                "removed (it may be read-only, locked with uchg, or on a read-only volume)."
            ),
        ) from exc
    return digest


def _format_ext_breakdown(
    ext_counts: Counter[str],
    ext_bytes: Counter[str],
    done_ext_counts: Counter[str] | None = None,
) -> str:
    """Format per-extension counts and sizes, e.g. 'ARW: 5/5 · 3.10 GB, JPG: 5/5 · 327.7 MB'."""
    parts: list[str] = []
    for ext, total in sorted(ext_counts.items()):
        size_str = format_bytes(ext_bytes.get(ext, 0))
        if done_ext_counts is not None:
            done = done_ext_counts.get(ext, 0)
            parts.append(f"{ext}: {done}/{total} · {size_str}")
        else:
            parts.append(f"{ext}: {total} · {size_str}")
    return ", ".join(parts)


def get_category_colors(theme: Theme) -> dict[str, Callable[[str], str]]:
    """Return consistent color styling functions per media category."""
    return {
        "Videos": theme.cyan,
        "360 Videos": theme.magenta,
        "Photos": theme.green,
        "Metadata": theme.yellow,
    }


def print_type_counts(
    theme: Theme,
    items_by_category: dict[str, Counter[str]],
    bytes_by_category: dict[str, Counter[str]],
    title: str,
    total_files: int,
    total_bytes: int,
    category_order: Sequence[str] = CATEGORY_ORDER,
) -> None:
    """Render a clean breakdown of file counts and sizes by media category and extension."""
    header_stats = f"{total_files} file{'s' if total_files != 1 else ''} · {format_bytes(total_bytes)}"
    print(f"{theme.bold(title)} {theme.dim(f'({header_stats})')}")

    cat_colors = get_category_colors(theme)

    for cat in category_order:
        ext_counts = items_by_category.get(cat)
        if not ext_counts:
            continue
        ext_bytes = bytes_by_category.get(cat, Counter())
        cat_total = sum(ext_counts.values())
        cat_bytes = sum(ext_bytes.values())
        ext_summary = _format_ext_breakdown(ext_counts, ext_bytes)
        color_fn = cat_colors.get(cat, theme.cyan)
        label = color_fn(f"{cat:<11}")
        count_str = theme.bold(f"{cat_total:>4}")
        size_str = f"{format_bytes(cat_bytes):>9}"
        detail = theme.dim(f"({ext_summary})")
        print(f"  {label} {count_str}  {size_str}  {detail}")


class StatusSpinner:
    """Single-line animated spinner for filesystem crawling and metadata reading."""

    def __init__(self, theme: Theme, enabled: bool) -> None:
        self.theme = theme
        self.enabled = enabled
        self.idx = 0
        self.last_draw = 0.0
        self.active = False

    def __enter__(self) -> Self:
        if self.enabled:
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()
            self.active = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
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
    """Live terminal dashboard with per-type counts/sizes, scrolling file feed, and progress bar."""

    def __init__(
        self,
        theme: Theme,
        total_files: int,
        total_bytes: int,
        live: bool,
        op_verb: str,
        planned_by_cat: dict[str, Counter[str]],
        planned_bytes_by_cat: dict[str, Counter[str]],
        category_order: Sequence[str],
        max_scroll_lines: int = 10,
    ) -> None:
        self.theme = theme
        self.total_files = max(1, total_files)
        self.total_bytes = total_bytes
        self.live = live
        self.op_verb = op_verb
        self.planned_by_cat = planned_by_cat
        self.planned_bytes_by_cat = planned_bytes_by_cat
        self.active_categories = [c for c in category_order if planned_by_cat.get(c)]
        self.max_scroll_lines = max(1, max_scroll_lines)
        self._cat_colors = get_category_colors(theme)

        self.completed_files = 0
        self.completed_bytes = 0
        self.transferred_bytes = 0
        self.done_files_by_cat: dict[str, Counter[str]] = {c: Counter() for c in self.active_categories}
        self.done_bytes_by_cat: Counter[str] = Counter()
        self.start_time = time.monotonic()
        self.last_draw = 0.0
        self.spinner_idx = 0

        self.scroll_lines = self.max_scroll_lines
        self.history: deque[str] = deque(maxlen=self.scroll_lines)
        self.active_line: str | None = None
        self.drawn_height = 0

    def __enter__(self) -> Self:
        if self.live:
            term = shutil.get_terminal_size(fallback=(100, 24))
            overhead = len(self.active_categories) + 8
            self.scroll_lines = max(1, min(self.max_scroll_lines, self.total_files, term.lines - overhead))
            self.history = deque(maxlen=self.scroll_lines)
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()
            self.render(force=True)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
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
        verb: str | None = None,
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
        issue_labels: dict[str, str] = {
            VerifyIssueKind.MISSING: "MISS  ",
            VerifyIssueKind.PARTIAL: "PART  ",
            VerifyIssueKind.SIZE: "SIZE  ",
            VerifyIssueKind.CORRUPT: "CORRPT",
        }
        if status == TransferAction.SKIP:
            icon = self.theme.dim("·")
            tag = self.theme.dim("SKIP  ")
            line = f" {icon} {tag} {self.theme.dim(name)} {self.theme.dim('->')} {self.theme.dim(str(rel_dest))}"
            if extra:
                line += f" {self.theme.dim(extra)}"
        elif status == "ok":
            icon = self.theme.green("✓")
            tag = self.theme.green("OK    ")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.dim(extra)}"
        elif status in issue_labels:
            icon = self.theme.red("✗")
            tag = self.theme.red(issue_labels[status])
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.red(extra)}"
        elif status == TransferAction.RESUME:
            icon = self.theme.cyan("✓")
            tag = self.theme.cyan("RESUME")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.cyan(extra)}"
        elif status == TransferAction.FORCE:
            icon = self.theme.yellow("✓")
            tag = self.theme.yellow("FORCE ")
            line = f" {icon} {tag} {name} {self.theme.dim('->')} {rel_dest}"
            if extra:
                line += f" {self.theme.yellow(extra)}"
        elif status == TransferAction.RENAME:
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

    def mark_file_done(self, category: str, ext: str) -> None:
        self.completed_files += 1
        self.done_files_by_cat.setdefault(category, Counter())[ext] += 1

    def advance_bytes(self, delta: int, category: str = "", transferred: bool = True) -> None:
        self.completed_bytes += delta
        if category:
            self.done_bytes_by_cat[category] += delta
        if transferred:
            self.transferred_bytes += delta

    def _build_category_lines(self, cols: int) -> list[str]:
        rows: list[str] = []
        for cat in self.active_categories:
            ext_counts = self.planned_by_cat[cat]
            ext_bytes = self.planned_bytes_by_cat.get(cat, Counter())
            done_exts = self.done_files_by_cat.get(cat, Counter())
            cat_total = sum(ext_counts.values())
            cat_done = sum(done_exts.values())
            cat_total_bytes = sum(ext_bytes.values())
            cat_done_bytes = min(cat_total_bytes, self.done_bytes_by_cat.get(cat, 0))

            color_fn = self._cat_colors.get(cat, self.theme.cyan)
            label = color_fn(f"{cat:<11}")
            count_raw = f"{cat_done}/{cat_total}"
            count_str = (
                self.theme.bold_green(f"{count_raw:>7}")
                if cat_done >= cat_total
                else self.theme.bold(f"{count_raw:>7}")
            )
            size_str = f"{format_bytes(cat_done_bytes):>9} / {format_bytes(cat_total_bytes):<9}"
            ext_summary = _format_ext_breakdown(ext_counts, ext_bytes, done_ext_counts=done_exts)
            row = f"  {label} {count_str}  {size_str}  {self.theme.dim(f'({ext_summary})')}"
            rows.append(truncate_ansi(row, cols - 1))
        return rows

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
        filled = round(bar_width * ratio)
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

        if self.op_verb == "MOVE":
            title_text = " Moving Files "
        elif self.op_verb == "VERIFY":
            title_text = " Verifying Files "
        else:
            title_text = " Copying Files "
        top_fill = max(0, cols - len(title_text) - 4)
        top_border = self.theme.dim("┌─") + self.theme.bold(title_text) + self.theme.dim("─" * top_fill + "┐")
        bottom_border = self.theme.dim("└" + "─" * max(0, cols - 3) + "┘")

        visible_entries: list[str] = list(self.history)
        if self.active_line is not None:
            if len(visible_entries) >= self.scroll_lines:
                visible_entries = visible_entries[-(self.scroll_lines - 1) :]
            visible_entries.append(self.active_line)
        else:
            visible_entries = visible_entries[-self.scroll_lines :]

        lines: list[str] = [*self._build_category_lines(cols), "", top_border]
        for idx in range(self.scroll_lines):
            content = visible_entries[idx] if idx < len(visible_entries) else ""
            clipped = truncate_ansi(content, inner_width)
            pad = max(0, inner_width - visible_len(clipped))
            lines.append(f"{self.theme.dim('│')}{clipped}{' ' * pad}{self.theme.dim('│')}")
        lines.append(bottom_border)
        lines.append(self._build_progress_line(cols))

        buf: list[str] = []
        if self.drawn_height > 0:
            buf.append(f"\x1b[{self.drawn_height}A")
        for ln in lines:
            buf.append(f"\r\x1b[2K{ln}\n")
        self.drawn_height = len(lines)
        sys.stdout.write("".join(buf))
        sys.stdout.flush()


@dataclass
class TransferStats:
    copied_count: int = 0
    resumed_count: int = 0
    skipped_count: int = 0
    renamed_count: int = 0
    copied_by_cat: Counter[str] = field(default_factory=Counter)
    skipped_by_cat: Counter[str] = field(default_factory=Counter)
    done_ext_by_cat: dict[str, Counter[str]] = field(default_factory=dict)


def handle_init_config(args: argparse.Namespace, project_dir: Path, theme: Theme) -> int:
    """Write a commented default import_media.toml and return the CLI exit code."""
    target_cfg = (
        args.config.expanduser().resolve()
        if args.config is not None
        else (project_dir / DEFAULT_CONFIG_NAME)
    )
    if target_cfg.is_dir():
        err = ImportMediaError(
            operation="creating default config file",
            dst=target_cfg,
            reason="Target path is a directory, not a file.",
            hint=f"Pass a file path such as -c {target_cfg / DEFAULT_CONFIG_NAME}.",
        )
        print(err.format_message(theme), file=sys.stderr)
        return 1
    if target_cfg.exists() and not args.force:
        print(
            f"Error: Config file already exists: {target_cfg}\n"
            "Pass --force to overwrite it.",
            file=sys.stderr,
        )
        return 1
    try:
        target_cfg.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        err = _os_error("creating config parent folder", exc, dst=target_cfg.parent)
        print(err.format_message(theme), file=sys.stderr)
        return 1
    try:
        target_cfg.write_text(render_default_toml(), encoding="utf-8")
    except OSError as exc:
        print(_os_error("writing default config file", exc, dst=target_cfg).format_message(theme), file=sys.stderr)
        return 1
    print(f"Created default config: {target_cfg}")
    return 0


def _safe_stat_size_mtime(path: Path) -> tuple[int, int] | None:
    """Return (st_size, st_mtime_ns) for path, or None if unreadable."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _match_primary_manifest(
    src: Path,
    manifest: TransferManifest | None,
    project_dir: Path,
    type_cfg: MediaTypeConfig,
    date_priority: DatePriority,
) -> tuple[ManifestEntry, Path, datetime] | None:
    """Return (entry, dest_path, shoot_dt) when a primary file matches a valid manifest record."""
    if manifest is None:
        return None
    src_stat = _safe_stat_size_mtime(src)
    if src_stat is None:
        return None
    for entry in manifest.find_by_source(src, src_stat[0], src_stat[1]):
        if entry.type_key != type_cfg.key or entry.date_priority != date_priority:
            continue
        try:
            shoot_dt = datetime.strptime(entry.shoot_date, "%Y-%m-%d")
        except ValueError:
            continue
        dest_path = project_dir / Path(entry.dest_rel)
        if _safe_file_size(dest_path) != entry.src_size:
            continue
        expected_dir = format_destination_dir(project_dir, type_cfg, src, shoot_dt)
        if dest_path.parent != expected_dir:
            continue
        return entry, dest_path, shoot_dt
    return None


def _match_sidecar_manifest(
    src: Path,
    manifest: TransferManifest | None,
    project_dir: Path,
    dest_dir: Path,
) -> tuple[ManifestEntry, Path] | None:
    """Return (entry, dest_path) when a sidecar file matches a valid manifest record in dest_dir."""
    if manifest is None:
        return None
    src_stat = _safe_stat_size_mtime(src)
    if src_stat is None:
        return None
    for entry in manifest.find_by_source(src, src_stat[0], src_stat[1]):
        dest_path = project_dir / Path(entry.dest_rel)
        if dest_path.parent != dest_dir:
            continue
        if _safe_file_size(dest_path) != entry.src_size:
            continue
        return entry, dest_path
    return None


def collect_planned_bundles(
    valid_sources: Sequence[Path],
    project_dir: Path,
    dest_roots: Sequence[Path],
    config: ImportConfig,
    date_priority: DatePriority,
    recursive: bool,
    include_videos: bool,
    include_photos: bool,
    include_extras: bool,
    theme: Theme,
    use_spinner: bool,
    warnings: list[str] | None = None,
    manifest: TransferManifest | None = None,
    use_manifest_cache: bool = True,
) -> list[list[PlannedTransfer]]:
    """Crawl source folders, pair sidecars via DirectorySidecarIndex, and build transfer bundles."""
    all_videos: list[Path] = []
    all_photos: list[Path] = []
    all_extras: dict[str, list[Path]] = {t.key: [] for t in config.extra_types}
    bundles: list[list[PlannedTransfer]] = []
    seen_files: set[Path] = set()
    sidecar_index = DirectorySidecarIndex()
    active_manifest = manifest if use_manifest_cache else None

    def add_bundle(
        primary: Path,
        sidecars: list[Path],
        dest_dir: Path,
        type_cfg: MediaTypeConfig,
        shoot_dt: datetime,
        date_source: str,
        primary_hit: tuple[ManifestEntry, Path] | None = None,
    ) -> None:
        bundle_items: list[PlannedTransfer] = []
        for idx, fpath in enumerate([primary, *sidecars]):
            seen_files.add(fpath)
            st_pair = _safe_stat_size_mtime(fpath)
            fsize, fmtime_ns = st_pair if st_pair is not None else (0, 0)
            m_dest: Path | None = None
            m_hash: str | None = None
            if idx == 0 and primary_hit is not None:
                m_entry, m_dest = primary_hit
                m_hash = m_entry.blake2b
            elif idx > 0 and active_manifest is not None:
                sc_hit = _match_sidecar_manifest(fpath, active_manifest, project_dir, dest_dir)
                if sc_hit is not None:
                    sc_entry, m_dest = sc_hit
                    m_hash = sc_entry.blake2b
            bundle_items.append(
                PlannedTransfer(
                    src=fpath,
                    dest_dir=dest_dir,
                    category=type_cfg.label if idx == 0 else "Metadata",
                    ext=fpath.suffix.lstrip(".").upper() or "FILE",
                    size=fsize,
                    is_primary=(idx == 0),
                    shoot_dt=shoot_dt,
                    date_source=date_source,
                    type_key=type_cfg.key,
                    src_mtime_ns=fmtime_ns,
                    manifest_dest=m_dest,
                    manifest_blake2b=m_hash,
                )
            )
        if bundle_items:
            bundles.append(bundle_items)

    with StatusSpinner(theme=theme, enabled=use_spinner) as spinner:
        total_dirs = 0
        spinner.update(theme.bold("Scanning folders…"), force=True)

        for src in valid_sources:
            base_dirs = total_dirs
            base_vids = len(all_videos)
            base_phs = len(all_photos)
            base_ext = sum(len(v) for v in all_extras.values())

            def on_crawl(
                dirs_n: int,
                vids_n: int,
                phs_n: int,
                ext_n: int,
                current_dir: str,
                b_dirs: int = base_dirs,
                b_vids: int = base_vids,
                b_phs: int = base_phs,
                b_ext: int = base_ext,
            ) -> None:
                nonlocal total_dirs
                total_dirs = b_dirs + dirs_n
                v_tot = b_vids + vids_n
                p_tot = b_phs + phs_n
                e_tot = b_ext + ext_n
                stats = f"{total_dirs} dir{'s' if total_dirs != 1 else ''}"
                if include_videos:
                    stats += f" · {v_tot} video{'s' if v_tot != 1 else ''}"
                if include_photos:
                    stats += f" · {p_tot} photo{'s' if p_tot != 1 else ''}"
                if include_extras and e_tot > 0:
                    stats += f" · {e_tot} other"
                spinner.update(f"{theme.bold('Scanning…')} {stats} {theme.dim('· ' + current_dir)}")

            vids, phs, exts_found = discover_media(
                src,
                exclude_dirs=dest_roots,
                recursive=recursive,
                config=config,
                include_videos=include_videos,
                include_photos=include_photos,
                include_extras=include_extras,
                on_progress=on_crawl if use_spinner else None,
                warnings=warnings,
            )
            all_videos.extend(vids)
            all_photos.extend(phs)
            for key, found_list in exts_found.items():
                all_extras[key].extend(found_list)

        total_extras = sum(len(v) for v in all_extras.values())
        if not (all_videos or all_photos or total_extras):
            return bundles

        # Group sibling photo stems by directory so Live Photo .aae/.xmp sidecars stay with the photo
        photo_stems_by_dir: dict[Path, set[str]] = {}
        for ph in all_photos:
            photo_stems_by_dir.setdefault(ph.parent, set()).add(ph.stem.lower())

        # Process RAW photos before non-RAW in each directory so bare-stem .xmp sidecars pair with RAW first
        all_photos.sort(
            key=lambda p: (
                str(p.parent).lower(),
                0 if p.suffix.lower() in config.photo.raw_extensions else 1,
                p.name.lower(),
            )
        )

        total_primary = len(all_videos) + len(all_photos) + total_extras
        processed_primary = 0
        all_video_sidecar_exts = config.all_video_sidecar_extensions

        # 1. Videos (regular + 360)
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
            sidecars = [
                s
                for s in sidecar_index.find_video_sidecars(video, sibling_photo_stems, all_video_sidecar_exts)
                if s not in seen_files
            ]
            is_360 = is_insta360_video(video, sidecars, video_360_cfg=config.video_360)
            type_cfg = config.video_360 if is_360 else config.video
            hit = _match_primary_manifest(video, active_manifest, project_dir, type_cfg, date_priority)
            if hit is not None:
                m_entry, m_dest, shoot_dt = hit
                add_bundle(
                    video,
                    sidecars,
                    m_dest.parent,
                    type_cfg,
                    shoot_dt,
                    m_entry.date_source,
                    primary_hit=(m_entry, m_dest),
                )
                continue
            shoot_dt, date_source = get_video_shoot_date(video, sidecars, date_priority=date_priority)
            dest_dir = format_destination_dir(project_dir, type_cfg, video, shoot_dt)
            add_bundle(video, sidecars, dest_dir, type_cfg, shoot_dt, date_source)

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

            sidecars = [
                s
                for s in sidecar_index.find_photo_sidecars(photo, config.photo.sidecar_extensions)
                if s not in seen_files
            ]
            hit = _match_primary_manifest(photo, active_manifest, project_dir, config.photo, date_priority)
            if hit is not None:
                m_entry, m_dest, shoot_dt = hit
                add_bundle(
                    photo,
                    sidecars,
                    m_dest.parent,
                    config.photo,
                    shoot_dt,
                    m_entry.date_source,
                    primary_hit=(m_entry, m_dest),
                )
                continue
            shoot_dt, date_source = get_photo_shoot_date(photo, sidecars, date_priority=date_priority)
            dest_dir = format_destination_dir(project_dir, config.photo, photo, shoot_dt)
            add_bundle(photo, sidecars, dest_dir, config.photo, shoot_dt, date_source)

        # 3. Custom extra types defined in import_media.toml
        for extra_cfg in config.extra_types:
            for fpath in all_extras.get(extra_cfg.key, []):
                processed_primary += 1
                spinner.update(
                    f"{theme.bold('Reading metadata…')} {processed_primary}/{total_primary} "
                    f"{theme.dim('· ' + fpath.name)}"
                )
                if fpath in seen_files:
                    continue
                seen_files.add(fpath)

                sidecars = [
                    s
                    for s in sidecar_index.find_photo_sidecars(fpath, extra_cfg.sidecar_extensions)
                    if s not in seen_files
                ]
                hit = _match_primary_manifest(fpath, active_manifest, project_dir, extra_cfg, date_priority)
                if hit is not None:
                    m_entry, m_dest, shoot_dt = hit
                    add_bundle(
                        fpath,
                        sidecars,
                        m_dest.parent,
                        extra_cfg,
                        shoot_dt,
                        m_entry.date_source,
                        primary_hit=(m_entry, m_dest),
                    )
                    continue
                filename_date = extract_date_from_filename(fpath)
                if date_priority is DatePriority.FILENAME and filename_date is not None:
                    shoot_dt, date_source = filename_date
                else:
                    embedded = extract_date_from_xml(sidecars) or extract_date_from_external_tools(fpath)
                    shoot_dt, date_source = choose_shoot_date(
                        fpath,
                        embedded,
                        date_priority=date_priority,
                        filename_date=filename_date,
                    )
                dest_dir = format_destination_dir(project_dir, extra_cfg, fpath, shoot_dt)
                add_bundle(fpath, sidecars, dest_dir, extra_cfg, shoot_dt, date_source)

    return bundles


def sort_bundles(bundles: list[list[PlannedTransfer]], sort_order: SortOrder) -> list[PlannedTransfer]:
    """Order transfer bundles according to sort_order and flatten into a transfer plan."""
    if sort_order is SortOrder.SMALLEST:
        bundles.sort(key=lambda b: (sum(item.size for item in b), b[0].src.name.lower()))
    elif sort_order is SortOrder.LARGEST:
        bundles.sort(key=lambda b: (-sum(item.size for item in b), b[0].src.name.lower()))
    elif sort_order is SortOrder.DATE:
        bundles.sort(key=lambda b: (b[0].shoot_dt.replace(tzinfo=None), b[0].src.name.lower()))
    return [item for bundle in bundles for item in bundle]


def print_header(
    theme: Theme,
    project_dir: Path,
    config: ImportConfig,
    verbose: bool,
    dry_run: bool,
    force: bool,
    verify_mode: VerifyMode | None = None,
    manifest: TransferManifest | None = None,
) -> None:
    """Print the script title, project/config paths, manifest info, and (when verbose) destination paths."""
    mode_tags: list[str] = []
    if verify_mode is VerifyMode.FAST:
        mode_tags.append(theme.cyan("[VERIFY]"))
    elif verify_mode is VerifyMode.FULL:
        mode_tags.append(theme.cyan("[VERIFY FULL]"))
    if dry_run:
        mode_tags.append(theme.yellow("[DRY RUN]"))
    if force:
        mode_tags.append(theme.yellow("[FORCE]"))
    tag_suffix = (" " + " ".join(mode_tags)) if mode_tags else ""
    print(f"{theme.bold_cyan('shootkit · import_media')}{tag_suffix}")

    header_rows: list[tuple[str, str]] = [("Project:", str(project_dir))]
    if config.config_path is not None:
        try:
            cfg_display = str(config.config_path.relative_to(project_dir))
        except ValueError:
            cfg_display = str(config.config_path)
        header_rows.append(("Config:", cfg_display))
    else:
        header_rows.append(("Config:", "defaults"))

    if manifest is not None and (verify_mode is not None or verbose):
        if manifest.loaded_from_disk:
            count = len(manifest.entries)
            header_rows.append(("Manifest:", f"{MANIFEST_FILENAME} ({count} {'entry' if count == 1 else 'entries'})"))
        else:
            header_rows.append(("Manifest:", "none"))

    if verbose:
        for type_cfg in config.all_types:
            dest_base = project_dir / Path(type_cfg.destination)
            fmt = type_cfg.folder_format.strip("/")
            dest_display = f"{dest_base}/{fmt}" if fmt else str(dest_base)
            header_rows.append((f"{type_cfg.label}:", dest_display))

    label_width = max(len(lbl) for lbl, _ in header_rows)
    for lbl, val in header_rows:
        print(f"{theme.dim(f'{lbl:<{label_width}}')} {val}")
    print()


@dataclass
class VerifyTarget:
    src: Path
    dest_path: Path
    category: str
    ext: str
    expected_size: int
    expected_blake2b: str | None = None
    from_manifest: bool = False
    source_available: bool = True


@dataclass
class VerifyIssue:
    kind: VerifyIssueKind
    src: Path
    dest_path: Path
    detail: str


@dataclass
class VerifyStats:
    ok_count: int = 0
    ok_by_cat: Counter[str] = field(default_factory=Counter)
    issue_by_cat: Counter[str] = field(default_factory=Counter)
    done_ext_by_cat: dict[str, Counter[str]] = field(default_factory=dict)
    issues: list[VerifyIssue] = field(default_factory=list)


def _rel_display(path: Path, project_dir: Path) -> Path:
    try:
        return path.relative_to(project_dir)
    except ValueError:
        return path


def _make_manifest_entry(
    item: PlannedTransfer,
    dest_path: Path,
    project_dir: Path,
    date_priority: DatePriority,
    blake2b_digest: str | None,
) -> ManifestEntry:
    rel_dest = _rel_display(dest_path, project_dir)
    return ManifestEntry(
        src_path=str(item.src),
        src_size=item.size,
        src_mtime_ns=item.src_mtime_ns,
        dest_rel=rel_dest.as_posix(),
        blake2b=blake2b_digest,
        type_key=item.type_key,
        category=item.category,
        ext=item.ext,
        shoot_date=item.shoot_dt.strftime("%Y-%m-%d"),
        date_source=item.date_source,
        date_priority=date_priority.value,
        is_primary=item.is_primary,
    )


def execute_plan(
    plan: Sequence[PlannedTransfer],
    project_dir: Path,
    planned_by_cat: dict[str, Counter[str]],
    planned_bytes_by_cat: dict[str, Counter[str]],
    cat_order: Sequence[str],
    args: argparse.Namespace,
    date_priority: DatePriority,
    verbose: bool,
    scroll_lines: int,
    theme: Theme,
    use_live_ui: bool,
    manifest: TransferManifest | None = None,
    warnings: list[str] | None = None,
) -> tuple[TransferStats, float, list[VerifyTarget]]:
    """Execute all planned transfers with live progress reporting and return stats, elapsed time, and verify targets."""
    total_files = len(plan)
    total_bytes = sum(item.size for item in plan)
    op_verb = "MOVE" if args.move else "COPY"
    stats = TransferStats()
    verify_targets: list[VerifyTarget] = []
    start_time = time.monotonic()

    try:
        with TransferUI(
            theme=theme,
            total_files=total_files,
            total_bytes=total_bytes,
            live=use_live_ui,
            op_verb=op_verb,
            planned_by_cat=planned_by_cat,
            planned_bytes_by_cat=planned_bytes_by_cat,
            category_order=cat_order,
            max_scroll_lines=scroll_lines,
        ) as ui:
            for item in plan:
                try:
                    # Fast path: verified manifest hit skips disk reads when not forcing
                    if not args.force and item.manifest_dest is not None:
                        dest_path = item.manifest_dest
                        rel_dest = _rel_display(dest_path, project_dir)
                        if not args.dry_run:
                            stray_part = get_part_path(dest_path)
                            if stray_part.exists():
                                with contextlib.suppress(OSError):
                                    stray_part.unlink()
                        stats.skipped_count += 1
                        stats.skipped_by_cat[item.category] += 1
                        stats.done_ext_by_cat.setdefault(item.category, Counter())[item.ext] += 1
                        ui.mark_file_done(item.category, item.ext)
                        ui.advance_bytes(item.size, category=item.category, transferred=False)
                        skip_note = "(verified in manifest)" if verbose else "(already exists)"
                        ui.add_completed("skip", item.src.name, rel_dest, skip_note)
                        verify_targets.append(
                            VerifyTarget(
                                src=item.src,
                                dest_path=dest_path,
                                category=item.category,
                                ext=item.ext,
                                expected_size=item.size,
                                expected_blake2b=item.manifest_blake2b,
                                from_manifest=True,
                                source_available=True,
                            )
                        )
                        continue

                    try:
                        res = resolve_destination_path(item.src, item.dest_dir, force=args.force, src_size=item.size)
                    except OSError as exc:
                        raise _os_error(
                            "checking destination path",
                            exc,
                            src=item.src,
                            dst=item.dest_dir / item.src.name,
                        ) from exc

                    dest_path = res.dest_path
                    action = res.action
                    rel_dest = _rel_display(dest_path, project_dir)

                    if action is TransferAction.SKIP:
                        if not args.dry_run:
                            stray_part = get_part_path(dest_path)
                            if stray_part.exists():
                                with contextlib.suppress(OSError):
                                    stray_part.unlink()
                            if manifest is not None:
                                prev_entry = manifest.get_by_dest(rel_dest.as_posix())
                                prev_hash = (
                                    prev_entry.blake2b
                                    if (prev_entry is not None and prev_entry.src_size == item.size)
                                    else None
                                )
                                manifest.record(
                                    _make_manifest_entry(item, dest_path, project_dir, date_priority, prev_hash)
                                )
                        else:
                            prev_hash = None
                        stats.skipped_count += 1
                        stats.skipped_by_cat[item.category] += 1
                        stats.done_ext_by_cat.setdefault(item.category, Counter())[item.ext] += 1
                        ui.mark_file_done(item.category, item.ext)
                        ui.advance_bytes(item.size, category=item.category, transferred=False)
                        ui.add_completed("skip", item.src.name, rel_dest, "(already exists)")
                        verify_targets.append(
                            VerifyTarget(
                                src=item.src,
                                dest_path=dest_path,
                                category=item.category,
                                ext=item.ext,
                                expected_size=item.size,
                                expected_blake2b=prev_hash if not args.dry_run else None,
                                from_manifest=bool(prev_hash) if not args.dry_run else False,
                                source_available=True,
                            )
                        )
                        continue

                    extra_parts: list[str] = []
                    if verbose and item.is_primary:
                        extra_parts.append(f"[{item.shoot_dt.strftime('%Y-%m-%d')} via {item.date_source}]")
                    if action is TransferAction.RESUME:
                        extra_parts.append(f"(resumed from {format_bytes(res.resume_offset)})")
                    if action is TransferAction.FORCE and res.overwrites:
                        extra_parts.append("(overwritten)")
                    if res.renamed:
                        extra_parts.append("(renamed)")
                        stats.renamed_count += 1
                    extra_str = " ".join(extra_parts)

                    if args.dry_run:
                        stats.copied_count += 1
                        if action is TransferAction.RESUME:
                            stats.resumed_count += 1
                        stats.copied_by_cat[item.category] += 1
                        stats.done_ext_by_cat.setdefault(item.category, Counter())[item.ext] += 1
                        ui.mark_file_done(item.category, item.ext)
                        ui.advance_bytes(item.size, category=item.category, transferred=True)
                        ui.add_completed(action, item.src.name, rel_dest, extra_str)
                        continue

                    try:
                        item.dest_dir.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        raise _os_error(
                            "creating destination folder",
                            exc,
                            src=item.src,
                            dst=item.dest_dir,
                        ) from exc

                    file_done = res.resume_offset
                    if res.resume_offset > 0:
                        ui.advance_bytes(res.resume_offset, category=item.category, transferred=False)

                    active_verb = (
                        "RESUME"
                        if action is TransferAction.RESUME
                        else ("FORCE" if action is TransferAction.FORCE else op_verb)
                    )
                    ui.set_active(item.src.name, rel_dest, file_done, item.size, verb=active_verb)
                    ui.render(force=True)

                    def on_chunk(
                        nbytes: int,
                        fname: str = item.src.name,
                        rdest: Path = rel_dest,
                        fsize: int = item.size,
                        verb: str = active_verb,
                        cat: str = item.category,
                    ) -> None:
                        nonlocal file_done
                        file_done += nbytes
                        ui.advance_bytes(nbytes, category=cat, transferred=True)
                        ui.set_active(fname, rdest, file_done, fsize, verb=verb)
                        ui.render()

                    digest: str | None
                    if args.move:
                        digest = move_file_with_progress(
                            item.src,
                            dest_path,
                            item.size,
                            on_chunk,
                            resume_offset=res.resume_offset,
                            promote_existing=res.promote_existing,
                        )
                    else:
                        digest = copy_file_with_progress(
                            item.src,
                            dest_path,
                            on_chunk,
                            resume_offset=res.resume_offset,
                            promote_existing=res.promote_existing,
                        )

                    if manifest is not None:
                        manifest.record(_make_manifest_entry(item, dest_path, project_dir, date_priority, digest))
                    verify_targets.append(
                        VerifyTarget(
                            src=item.src,
                            dest_path=dest_path,
                            category=item.category,
                            ext=item.ext,
                            expected_size=item.size,
                            expected_blake2b=digest,
                            from_manifest=digest is not None,
                            source_available=not args.move,
                        )
                    )
                except ImportMediaError as exc:
                    exc.completed_files = stats.copied_count
                    raise

                stats.copied_count += 1
                if action is TransferAction.RESUME:
                    stats.resumed_count += 1
                stats.copied_by_cat[item.category] += 1
                stats.done_ext_by_cat.setdefault(item.category, Counter())[item.ext] += 1
                ui.mark_file_done(item.category, item.ext)
                ui.add_completed(action, item.src.name, rel_dest, extra_str)
    finally:
        if manifest is not None and not args.dry_run:
            manifest.save(warnings=warnings)

    return stats, time.monotonic() - start_time, verify_targets


def build_verify_targets_from_plan(
    plan: Sequence[PlannedTransfer],
    project_dir: Path,
    manifest: TransferManifest | None,
) -> list[VerifyTarget]:
    """Resolve each planned source file to its expected destination path for verification."""
    targets: list[VerifyTarget] = []
    for item in plan:
        if item.manifest_dest is not None:
            targets.append(
                VerifyTarget(
                    src=item.src,
                    dest_path=item.manifest_dest,
                    category=item.category,
                    ext=item.ext,
                    expected_size=item.size,
                    expected_blake2b=item.manifest_blake2b,
                    from_manifest=True,
                    source_available=True,
                )
            )
            continue

        matched_entry = (
            next(
                (
                    e
                    for e in manifest.find_by_source(item.src, item.size, item.src_mtime_ns)
                    if (project_dir / Path(e.dest_rel)).parent == item.dest_dir
                ),
                None,
            )
            if manifest is not None
            else None
        )
        if matched_entry is not None:
            targets.append(
                VerifyTarget(
                    src=item.src,
                    dest_path=project_dir / Path(matched_entry.dest_rel),
                    category=item.category,
                    ext=item.ext,
                    expected_size=item.size,
                    expected_blake2b=matched_entry.blake2b,
                    from_manifest=True,
                    source_available=True,
                )
            )
            continue

        try:
            res = resolve_destination_path(item.src, item.dest_dir, force=False, src_size=item.size)
        except OSError as exc:
            raise _os_error(
                "checking destination path",
                exc,
                src=item.src,
                dst=item.dest_dir / item.src.name,
            ) from exc
        targets.append(
            VerifyTarget(
                src=item.src,
                dest_path=res.dest_path,
                category=item.category,
                ext=item.ext,
                expected_size=item.size,
                expected_blake2b=None,
                from_manifest=False,
                source_available=True,
            )
        )
    return targets


def build_verify_targets_from_manifest(
    manifest: TransferManifest,
    project_dir: Path,
    *,
    include_videos: bool,
    include_photos: bool,
    include_extras: bool,
) -> list[VerifyTarget]:
    """Build verification targets directly from manifest entries (when no source folders are passed)."""
    targets: list[VerifyTarget] = []
    for entry in manifest.entries.values():
        if entry.type_key in {"video", "video_360"} and not include_videos:
            continue
        if entry.type_key == "photo" and not include_photos:
            continue
        if entry.type_key not in {"video", "video_360", "photo", ""} and not include_extras:
            continue
        src_path = Path(entry.src_path)
        targets.append(
            VerifyTarget(
                src=src_path,
                dest_path=project_dir / Path(entry.dest_rel),
                category=entry.category,
                ext=entry.ext,
                expected_size=entry.src_size,
                expected_blake2b=entry.blake2b,
                from_manifest=True,
                source_available=src_path.is_file(),
            )
        )
    targets.sort(key=lambda t: (t.expected_size, t.src.name.lower()))
    return targets


def _find_orphaned_part_files(dest_roots: Sequence[Path], known_parts: set[Path]) -> list[Path]:
    """Find any stray .*.part files under project destination folders not already accounted for."""
    orphans: list[Path] = []
    seen: set[Path] = set()
    for root in dest_roots:
        if not root.is_dir():
            continue
        for dirpath, _dirs, files in os.walk(root, followlinks=False):
            for fname in sorted(files):
                if fname.startswith(".") and fname.endswith(".part"):
                    part_p = Path(dirpath) / fname
                    if part_p not in known_parts and part_p not in seen:
                        seen.add(part_p)
                        orphans.append(part_p)
    orphans.sort()
    return orphans


def handle_remove_orphans(
    args: argparse.Namespace,
    project_dir: Path,
    config: ImportConfig,
    dest_roots: Sequence[Path],
    theme: Theme,
) -> int:
    """Find and remove orphaned .*.part staging files inside the project's destination folders."""
    if args.videos_only:
        scan_roots = [
            project_dir / Path(config.video.destination),
            project_dir / Path(config.video_360.destination),
        ]
    elif args.photos_only:
        scan_roots = [project_dir / Path(config.photo.destination)]
    else:
        scan_roots = list(dest_roots)

    mode_tags = [theme.cyan("[REMOVE ORPHANS]")]
    if args.dry_run:
        mode_tags.append(theme.yellow("[DRY RUN]"))
    print(f"{theme.bold_cyan('shootkit · import_media')} {' '.join(mode_tags)}")
    print(f"{theme.dim('Project:')} {project_dir}\n")

    orphans = _find_orphaned_part_files(scan_roots, set())
    if not orphans:
        print("No orphaned .part files found.")
        return 0

    removed_count = 0
    freed_bytes = 0
    for part_path in orphans:
        size = _safe_file_size(part_path) or 0
        rel_path = _rel_display(part_path, project_dir)
        final_name = part_path.name[1:-5]
        final_exists = bool(final_name) and (part_path.parent / final_name).is_file()
        note = "(final file exists)" if final_exists else "(incomplete transfer)"

        if args.dry_run:
            print(
                f"  {theme.yellow('·')} {theme.yellow('REMOVE')} {rel_path} "
                f"{theme.dim(f'({format_bytes(size)}) {note}')}"
            )
            removed_count += 1
            freed_bytes += size
            continue

        _make_writable(part_path)
        try:
            part_path.unlink()
        except OSError as exc:
            err = _os_error("removing orphaned .part file", exc, dst=part_path)
            print(f"\n{err.format_message(theme)}", file=sys.stderr)
            return 1

        print(
            f"  {theme.green('✓')} {theme.green('REMOVE')} {rel_path} "
            f"{theme.dim(f'({format_bytes(size)}) {note}')}"
        )
        removed_count += 1
        freed_bytes += size

    print()
    noun = "file" if removed_count == 1 else "files"
    if args.dry_run:
        print(
            f"{theme.yellow('[DRY RUN]')} Would remove {removed_count} orphaned .part {noun} "
            f"({format_bytes(freed_bytes)})."
        )
    else:
        print(
            f"{theme.bold_green('Cleaned up')} {removed_count} orphaned .part {noun} "
            f"(freed {format_bytes(freed_bytes)})."
        )
    return 0


def execute_verification(
    targets: Sequence[VerifyTarget],
    project_dir: Path,
    dest_roots: Sequence[Path],
    cat_order: Sequence[str],
    mode: VerifyMode,
    verbose: bool,
    scroll_lines: int,
    theme: Theme,
    use_live_ui: bool,
) -> tuple[VerifyStats, dict[str, Counter[str]], dict[str, Counter[str]], float]:
    """Verify transferred files (VerifyMode.FAST for presence/size/parts, VerifyMode.FULL for BLAKE2b checksums)."""
    planned_by_cat: dict[str, Counter[str]] = {}
    planned_bytes_by_cat: dict[str, Counter[str]] = {}
    for target in targets:
        planned_by_cat.setdefault(target.category, Counter())[target.ext] += 1
        planned_bytes_by_cat.setdefault(target.category, Counter())[target.ext] += target.expected_size

    total_files = len(targets)
    total_bytes = sum(t.expected_size for t in targets)
    stats = VerifyStats()
    known_parts: set[Path] = set()
    start_time = time.monotonic()

    with TransferUI(
        theme=theme,
        total_files=total_files,
        total_bytes=total_bytes,
        live=use_live_ui,
        op_verb="VERIFY",
        planned_by_cat=planned_by_cat,
        planned_bytes_by_cat=planned_bytes_by_cat,
        category_order=cat_order,
        max_scroll_lines=scroll_lines,
    ) as ui:
        for target in targets:
            rel_dest = _rel_display(target.dest_path, project_dir)
            part_path = get_part_path(target.dest_path)
            known_parts.add(part_path)

            dest_size = _safe_file_size(target.dest_path)
            part_size = _safe_file_size(part_path)

            if dest_size is None:
                if part_size is not None:
                    detail = f"{format_bytes(part_size)} / {format_bytes(target.expected_size)} in .part"
                    stats.issues.append(VerifyIssue(VerifyIssueKind.PARTIAL, target.src, target.dest_path, detail))
                    stats.issue_by_cat[target.category] += 1
                    ui.advance_bytes(target.expected_size, category=target.category, transferred=False)
                    ui.add_completed(VerifyIssueKind.PARTIAL, target.src.name, rel_dest, f"({detail})")
                else:
                    detail = "file not found at destination"
                    stats.issues.append(VerifyIssue(VerifyIssueKind.MISSING, target.src, target.dest_path, detail))
                    stats.issue_by_cat[target.category] += 1
                    ui.advance_bytes(target.expected_size, category=target.category, transferred=False)
                    ui.add_completed(VerifyIssueKind.MISSING, target.src.name, rel_dest, f"({detail})")
                continue

            if dest_size != target.expected_size:
                detail = f"expected {format_bytes(target.expected_size)}, got {format_bytes(dest_size)}"
                stats.issues.append(VerifyIssue(VerifyIssueKind.SIZE, target.src, target.dest_path, detail))
                stats.issue_by_cat[target.category] += 1
                ui.advance_bytes(target.expected_size, category=target.category, transferred=False)
                ui.add_completed(VerifyIssueKind.SIZE, target.src.name, rel_dest, f"({detail})")
                continue

            if mode is VerifyMode.FAST:
                stats.ok_count += 1
                stats.ok_by_cat[target.category] += 1
                stats.done_ext_by_cat.setdefault(target.category, Counter())[target.ext] += 1
                ui.mark_file_done(target.category, target.ext)
                ui.advance_bytes(target.expected_size, category=target.category, transferred=False)
                note = "(manifest)" if (verbose and target.from_manifest) else ("(size)" if verbose else "")
                ui.add_completed("ok", target.src.name, rel_dest, note)
                continue

            # VerifyMode.FULL: 100% BLAKE2b verification
            file_done = 0
            ui.set_active(target.src.name, rel_dest, 0, target.expected_size, verb="VERIFY")
            ui.render(force=True)

            def on_chunk(
                nbytes: int,
                fname: str = target.src.name,
                rdest: Path = rel_dest,
                fsize: int = target.expected_size,
                cat: str = target.category,
            ) -> None:
                nonlocal file_done
                file_done += nbytes
                ui.advance_bytes(nbytes, category=cat, transferred=True)
                ui.set_active(fname, rdest, file_done, fsize, verb="VERIFY")
                ui.render()

            try:
                actual_hash = hash_file_blake2b(target.dest_path, on_chunk=on_chunk)
            except OSError as exc:
                raise _os_error(
                    "reading destination file during verification",
                    exc,
                    src=target.src,
                    dst=target.dest_path,
                ) from exc

            expected_hash = target.expected_blake2b
            method = "blake2b via manifest"
            if expected_hash is None:
                if target.source_available and target.src.is_file():
                    try:
                        expected_hash = hash_file_blake2b(target.src)
                    except OSError as exc:
                        raise _os_error(
                            "reading source file during verification",
                            exc,
                            src=target.src,
                            dst=target.dest_path,
                        ) from exc
                    method = "blake2b src vs dst"
                else:
                    expected_hash = actual_hash
                    method = "readable; no stored hash"

            if actual_hash != expected_hash:
                detail = "blake2b mismatch"
                stats.issues.append(VerifyIssue(VerifyIssueKind.CORRUPT, target.src, target.dest_path, detail))
                stats.issue_by_cat[target.category] += 1
                ui.add_completed(VerifyIssueKind.CORRUPT, target.src.name, rel_dest, f"({detail})")
                continue

            stats.ok_count += 1
            stats.ok_by_cat[target.category] += 1
            stats.done_ext_by_cat.setdefault(target.category, Counter())[target.ext] += 1
            ui.mark_file_done(target.category, target.ext)
            ui.add_completed("ok", target.src.name, rel_dest, f"({method})" if verbose else "")

    for orphan in _find_orphaned_part_files(dest_roots, known_parts):
        osize = _safe_file_size(orphan) or 0
        stats.issues.append(
            VerifyIssue(VerifyIssueKind.PARTIAL, orphan, orphan, f"orphaned .part file ({format_bytes(osize)})")
        )

    return stats, planned_by_cat, planned_bytes_by_cat, time.monotonic() - start_time


def print_verify_summary(
    theme: Theme,
    stats: VerifyStats,
    planned_by_cat: dict[str, Counter[str]],
    planned_bytes_by_cat: dict[str, Counter[str]],
    cat_order: Sequence[str],
    project_dir: Path,
    total_files: int,
    total_bytes: int,
    elapsed: float,
    mode: VerifyMode,
) -> None:
    """Print the verification summary table and any detected issues."""
    print()
    mode_label = "blake2b" if mode is VerifyMode.FULL else "fast"
    if not stats.issues:
        summary_meta = (
            f"{stats.ok_count}/{total_files} files · {format_bytes(total_bytes)} "
            f"· {mode_label} · in {format_duration(elapsed)}"
        )
        print(f"{theme.bold_green('Verified OK')} {theme.dim('(' + summary_meta + ')')}")
    else:
        issue_counts = Counter(issue.kind for issue in stats.issues)
        parts = [f"{stats.ok_count}/{total_files} ok"]
        for kind in VerifyIssueKind:
            if issue_counts[kind]:
                parts.append(f"{issue_counts[kind]} {kind}")
        parts.extend([format_bytes(total_bytes), mode_label, f"in {format_duration(elapsed)}"])
        print(f"{theme.red('Verification FAILED')} {theme.dim('(' + ' · '.join(parts) + ')')}")

    for cat in cat_order:
        ext_counts = planned_by_cat.get(cat)
        if not ext_counts:
            continue
        ext_bytes = planned_bytes_by_cat.get(cat, Counter())
        done_exts = stats.done_ext_by_cat.get(cat, Counter())
        cat_total = sum(ext_counts.values())
        cat_ok = stats.ok_by_cat.get(cat, 0)
        cat_bad = stats.issue_by_cat.get(cat, 0)
        cat_size = format_bytes(sum(ext_bytes.values()))
        ext_summary = _format_ext_breakdown(ext_counts, ext_bytes, done_ext_counts=done_exts)
        status_bits = f"{cat_ok} ok" + (f", {cat_bad} failed" if cat_bad else "")
        count_col = f"{cat_ok}/{cat_total}"
        print(f"  {cat:<11} {count_col:>7}  {cat_size:>9}  {status_bits:<22} {theme.dim(f'({ext_summary})')}")

    if stats.issues:
        print()
        print(theme.red(f"Issues ({len(stats.issues)}):"))
        for issue in stats.issues:
            rel_dest = _rel_display(issue.dest_path, project_dir)
            tag = issue.kind.upper()
            if issue.src == issue.dest_path:
                print(f"  {theme.red(f'{tag:<8}')} {rel_dest} {theme.dim(f'({issue.detail})')}")
            else:
                print(
                    f"  {theme.red(f'{tag:<8}')} {issue.src} {theme.dim('->')} {rel_dest} "
                    f"{theme.dim(f'({issue.detail})')}"
                )


def print_summary(
    theme: Theme,
    stats: TransferStats,
    planned_by_cat: dict[str, Counter[str]],
    planned_bytes_by_cat: dict[str, Counter[str]],
    cat_order: Sequence[str],
    total_bytes: int,
    elapsed: float,
    move: bool,
    dry_run: bool,
) -> None:
    """Print the final summary table broken down by category, completed count, size, and extension."""
    verb_past = "moved" if move else "copied"
    prefix = "[DRY RUN] Would have " if dry_run else ""

    print()
    summary_parts = [f"{prefix}{verb_past} {stats.copied_count}"]
    if stats.resumed_count:
        summary_parts.append(f"resumed {stats.resumed_count}")
    summary_parts.append(f"skipped {stats.skipped_count}")
    if stats.renamed_count:
        summary_parts.append(f"renamed {stats.renamed_count}")
    summary_parts.append(format_bytes(total_bytes))
    if not dry_run:
        summary_parts.append(f"in {format_duration(elapsed)}")

    print(f"{theme.bold_green('Summary')} {theme.dim('(' + ' · '.join(summary_parts) + ')')}")
    for cat in cat_order:
        ext_counts = planned_by_cat.get(cat)
        if not ext_counts:
            continue
        ext_bytes = planned_bytes_by_cat.get(cat, Counter())
        done_exts = stats.done_ext_by_cat.get(cat, Counter())
        cat_total = sum(ext_counts.values())
        cat_done = sum(done_exts.values())
        cat_size = format_bytes(sum(ext_bytes.values()))
        ext_summary = _format_ext_breakdown(ext_counts, ext_bytes, done_ext_counts=done_exts)
        c_cnt = stats.copied_by_cat.get(cat, 0)
        s_cnt = stats.skipped_by_cat.get(cat, 0)
        status_bits = f"{c_cnt} {verb_past}" + (f", {s_cnt} skipped" if s_cnt else "")
        count_col = f"{cat_done}/{cat_total}"
        print(f"  {cat:<11} {count_col:>7}  {cat_size:>9}  {status_bits:<22} {theme.dim(f'({ext_summary})')}")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    is_tty = sys.stdout.isatty()
    use_color = is_tty and not args.plain and ("NO_COLOR" not in os.environ)
    use_spinner = is_tty and not args.plain
    use_live_ui = is_tty and not args.plain and not args.dry_run
    theme = Theme(enabled=use_color)

    project_dir = args.project.expanduser().resolve()

    if args.init_config:
        return handle_init_config(args, project_dir, theme)

    verify_mode: VerifyMode | None = (
        VerifyMode.FULL if args.verify_full else (VerifyMode.FAST if args.verify else None)
    )
    if verify_mode is not None:
        bad_flags = [
            flag
            for flag, active in (("--dry-run", args.dry_run), ("--move", args.move), ("--force", args.force))
            if active
        ]
        if bad_flags:
            verify_flag = "--verify-full" if verify_mode is VerifyMode.FULL else "--verify"
            print(
                f"Error: {verify_flag} is read-only and cannot be combined with {', '.join(bad_flags)}.",
                file=sys.stderr,
            )
            return 2

    if args.remove_orphans:
        bad_flags = [flag for flag, active in (("--move", args.move), ("--force", args.force)) if active]
        if bad_flags:
            print(
                f"Error: --remove-orphans cannot be combined with {', '.join(bad_flags)}.",
                file=sys.stderr,
            )
            return 2
        if args.sources:
            print(
                "Error: --remove-orphans scans the project's destination folders and does not take source folders.\n"
                "Pass -p / --project to target a different project directory.",
                file=sys.stderr,
            )
            return 2

    if not args.sources and verify_mode is None and not args.remove_orphans:
        print(
            "Error: At least one source folder is required (or pass --init-config to generate a config file).",
            file=sys.stderr,
        )
        return 2

    if not project_dir.exists():
        print(
            f"Error: Project directory does not exist: {project_dir}\n"
            "Pass an existing project folder with -p / --project, or run from inside a project folder.",
            file=sys.stderr,
        )
        return 1
    if not project_dir.is_dir():
        print(
            f"Error: Project path is not a directory: {project_dir}\n"
            "Pass a project folder path to -p / --project.",
            file=sys.stderr,
        )
        return 1

    try:
        config = load_config(args.config, project_dir)
    except ImportMediaError as exc:
        print(exc.format_message(theme), file=sys.stderr)
        return 1
    except (FileNotFoundError, TypeError, ValueError) as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(_os_error("loading config", exc, src=args.config).format_message(theme), file=sys.stderr)
        return 1

    dest_roots = [project_dir / Path(t.destination) for t in config.all_types]
    if not any(d.is_dir() or (d.parent.is_dir() and d.parent != project_dir) for d in dest_roots):
        expected = ", ".join(t.destination for t in config.all_types[:3])
        print(
            f"Error: Expected project destination folders ({expected}) inside {project_dir}.\n"
            "Run this script from a project folder (based on project_template), "
            "or pass --project /path/to/project.",
            file=sys.stderr,
        )
        return 1

    if args.remove_orphans:
        return handle_remove_orphans(args, project_dir, config, dest_roots, theme)

    valid_sources: list[Path] = []
    for src in args.sources:
        resolved = src.expanduser().resolve()
        try:
            exists = resolved.exists()
            is_dir = resolved.is_dir()
        except OSError as exc:
            print(_os_error("accessing source path", exc, src=resolved).format_message(theme), file=sys.stderr)
            return 1
        if not exists:
            detail = f"{src} (resolved to {resolved})" if str(src) != str(resolved) else str(src)
            print(
                f"Error: Source folder does not exist: {detail}\n"
                "Check the path and make sure any external drive or network share is mounted.",
                file=sys.stderr,
            )
            return 1
        if not is_dir:
            print(
                f"Error: Source path is a file, not a folder: {src}\n"
                f"Pass the containing folder instead (e.g. {resolved.parent}).",
                file=sys.stderr,
            )
            return 1
        valid_sources.append(resolved)

    date_priority = args.date_priority or config.date_priority
    sort_order = args.sort or config.sort_order
    recursive = False if args.no_recursive else config.recursive
    verbose = args.verbose or config.verbose
    scroll_lines = args.scroll_lines if args.scroll_lines is not None else config.scroll_lines
    if scroll_lines < 1:
        print(f"Error: --scroll-lines must be >= 1 (got {scroll_lines}).", file=sys.stderr)
        return 1

    manifest_warnings: list[str] = []
    manifest = TransferManifest.load(project_dir, warnings=manifest_warnings)
    for warn in manifest_warnings:
        print(f"{theme.yellow('Warning:')} {warn}", file=sys.stderr)

    cat_order = config.category_order
    include_videos = not args.photos_only
    include_photos = not args.videos_only
    include_extras = not args.videos_only and not args.photos_only

    # Standalone --verify / --verify-full mode
    if verify_mode is not None:
        verify_targets: list[VerifyTarget]
        if valid_sources:
            scan_warnings: list[str] = []
            try:
                bundles = collect_planned_bundles(
                    valid_sources=valid_sources,
                    project_dir=project_dir,
                    dest_roots=dest_roots,
                    config=config,
                    date_priority=date_priority,
                    recursive=recursive,
                    include_videos=include_videos,
                    include_photos=include_photos,
                    include_extras=include_extras,
                    theme=theme,
                    use_spinner=use_spinner,
                    warnings=scan_warnings,
                    manifest=manifest,
                    use_manifest_cache=True,
                )
            except KeyboardInterrupt:
                print(f"\n{theme.red('Cancelled by user.')}", file=sys.stderr)
                return 130
            except ImportMediaError as exc:
                print(f"\n{exc.format_message(theme)}", file=sys.stderr)
                return 1
            except OSError as exc:
                print(f"\n{_os_error('scanning source folders', exc).format_message(theme)}", file=sys.stderr)
                return 1

            for warn in scan_warnings:
                print(f"{theme.yellow('Warning:')} {warn}", file=sys.stderr)

            if not bundles:
                print("No media files found.")
                return 0

            plan = sort_bundles(bundles, sort_order)
            try:
                verify_targets = build_verify_targets_from_plan(plan, project_dir, manifest)
            except ImportMediaError as exc:
                print(f"\n{exc.format_message(theme)}", file=sys.stderr)
                return 1
        else:
            if not manifest.loaded_from_disk or not manifest.entries:
                print(
                    f"Error: No transfer manifest found at {manifest.path}.\n"
                    "Pass one or more source folders to verify against (e.g. ./import_media.py --verify /path/src).",
                    file=sys.stderr,
                )
                return 1
            verify_targets = build_verify_targets_from_manifest(
                manifest,
                project_dir,
                include_videos=include_videos,
                include_photos=include_photos,
                include_extras=include_extras,
            )
            if not verify_targets:
                print("No matching files found in manifest.")
                return 0

        print_header(
            theme,
            project_dir,
            config,
            verbose=verbose,
            dry_run=False,
            force=False,
            verify_mode=verify_mode,
            manifest=manifest,
        )
        try:
            v_stats, v_by_cat, v_bytes_by_cat, v_elapsed = execute_verification(
                targets=verify_targets,
                project_dir=project_dir,
                dest_roots=dest_roots,
                cat_order=cat_order,
                mode=verify_mode,
                verbose=verbose,
                scroll_lines=scroll_lines,
                theme=theme,
                use_live_ui=use_live_ui,
            )
        except KeyboardInterrupt:
            print(f"\n{theme.red('Cancelled by user.')}", file=sys.stderr)
            return 130
        except ImportMediaError as exc:
            print(f"\n{exc.format_message(theme)}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"\n{_os_error('verifying files', exc).format_message(theme)}", file=sys.stderr)
            return 1

        print_verify_summary(
            theme=theme,
            stats=v_stats,
            planned_by_cat=v_by_cat,
            planned_bytes_by_cat=v_bytes_by_cat,
            cat_order=cat_order,
            project_dir=project_dir,
            total_files=len(verify_targets),
            total_bytes=sum(t.expected_size for t in verify_targets),
            elapsed=v_elapsed,
            mode=verify_mode,
        )
        return 1 if v_stats.issues else 0

    scan_warnings = []
    try:
        bundles = collect_planned_bundles(
            valid_sources=valid_sources,
            project_dir=project_dir,
            dest_roots=dest_roots,
            config=config,
            date_priority=date_priority,
            recursive=recursive,
            include_videos=include_videos,
            include_photos=include_photos,
            include_extras=include_extras,
            theme=theme,
            use_spinner=use_spinner,
            warnings=scan_warnings,
            manifest=manifest,
            use_manifest_cache=not args.force,
        )
    except KeyboardInterrupt:
        print(f"\n{theme.red('Cancelled by user.')}", file=sys.stderr)
        return 130
    except ImportMediaError as exc:
        print(f"\n{exc.format_message(theme)}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"\n{_os_error('scanning source folders', exc).format_message(theme)}", file=sys.stderr)
        return 1

    for warn in scan_warnings:
        print(f"{theme.yellow('Warning:')} {warn}", file=sys.stderr)

    if not bundles:
        print("No media files found.")
        return 0

    plan = sort_bundles(bundles, sort_order)
    planned_by_cat: dict[str, Counter[str]] = {}
    planned_bytes_by_cat: dict[str, Counter[str]] = {}
    for item in plan:
        planned_by_cat.setdefault(item.category, Counter())[item.ext] += 1
        planned_bytes_by_cat.setdefault(item.category, Counter())[item.ext] += item.size

    total_files = len(plan)
    total_bytes = sum(item.size for item in plan)

    print_header(
        theme,
        project_dir,
        config,
        verbose=verbose,
        dry_run=args.dry_run,
        force=args.force,
        manifest=manifest,
    )
    if not use_live_ui:
        print_type_counts(
            theme,
            planned_by_cat,
            planned_bytes_by_cat,
            "Found",
            total_files,
            total_bytes,
            category_order=cat_order,
        )
        print()

    save_warnings: list[str] = []
    try:
        stats, elapsed, completed_targets = execute_plan(
            plan=plan,
            project_dir=project_dir,
            planned_by_cat=planned_by_cat,
            planned_bytes_by_cat=planned_bytes_by_cat,
            cat_order=cat_order,
            args=args,
            date_priority=date_priority,
            verbose=verbose,
            scroll_lines=scroll_lines,
            theme=theme,
            use_live_ui=use_live_ui,
            manifest=manifest,
            warnings=save_warnings,
        )
    except KeyboardInterrupt:
        print(
            f"\n{theme.red('Cancelled by user.')} "
            f"{theme.dim('Partial transfer saved — re-run the same command to resume.')}",
            file=sys.stderr,
        )
        return 130
    except ImportMediaError as exc:
        print(f"\n{exc.format_message(theme)}", file=sys.stderr)
        if exc.completed_files > 0:
            verb_past = "moved" if args.move else "copied"
            print(
                theme.dim(
                    f"Completed {exc.completed_files}/{total_files} file(s) ({verb_past}) before error. "
                    "Re-run the same command after resolving the issue to resume."
                ),
                file=sys.stderr,
            )
        return 1
    except OSError as exc:
        print(f"\n{_os_error('transferring files', exc).format_message(theme)}", file=sys.stderr)
        return 1

    for warn in save_warnings:
        print(f"{theme.yellow('Warning:')} {warn}", file=sys.stderr)

    print_summary(
        theme=theme,
        stats=stats,
        planned_by_cat=planned_by_cat,
        planned_bytes_by_cat=planned_bytes_by_cat,
        cat_order=cat_order,
        total_bytes=total_bytes,
        elapsed=elapsed,
        move=args.move,
        dry_run=args.dry_run,
    )

    if not args.dry_run and config.post_verify is not PostVerifyMode.NONE and completed_targets:
        post_mode = VerifyMode.FULL if config.post_verify is PostVerifyMode.FULL else VerifyMode.FAST
        mode_tag = "VERIFY FULL" if post_mode is VerifyMode.FULL else "VERIFY"
        print(f"\n{theme.bold_cyan(f'Post-transfer verification [{mode_tag}]')}")
        try:
            v_stats, v_by_cat, v_bytes_by_cat, v_elapsed = execute_verification(
                targets=completed_targets,
                project_dir=project_dir,
                dest_roots=dest_roots,
                cat_order=cat_order,
                mode=post_mode,
                verbose=verbose,
                scroll_lines=scroll_lines,
                theme=theme,
                use_live_ui=use_live_ui,
            )
        except KeyboardInterrupt:
            print(f"\n{theme.red('Verification cancelled by user.')}", file=sys.stderr)
            return 130
        except ImportMediaError as exc:
            print(f"\n{exc.format_message(theme)}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"\n{_os_error('verifying transferred files', exc).format_message(theme)}", file=sys.stderr)
            return 1

        print_verify_summary(
            theme=theme,
            stats=v_stats,
            planned_by_cat=v_by_cat,
            planned_bytes_by_cat=v_bytes_by_cat,
            cat_order=cat_order,
            project_dir=project_dir,
            total_files=len(completed_targets),
            total_bytes=sum(t.expected_size for t in completed_targets),
            elapsed=v_elapsed,
            mode=post_mode,
        )
        if v_stats.issues:
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
