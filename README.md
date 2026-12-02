# shootkit

Templates and scripts for photography, cinematography, and videography workflows.

## Project Template

`project_template/` provides a standard folder structure for new shoots:

```text
project_template/
├── 00_project_files/
├── 01_source_files/
│   ├── 00_video/
│   ├── 01_audio/
│   │   ├── 00_music/
│   │   ├── 01_vfx/
│   │   └── 02_vo/
│   ├── 02_photo/
│   └── 03_360_video/
├── 02_exports/
└── import_media.py
```

## Quick Start

1. Copy `project_template/` to start a new project:

   ```bash
   cp -r project_template /path/to/my_project
   cd /path/to/my_project
   ```

2. Import footage and photos from an SD card or folder:

   ```bash
   ./import_media.py /path/to/source_folder
   ```

## How `import_media.py` Organizes Files

Files are organized by shoot date (using embedded metadata, sidecar XML/XMP, filename dates, and file timestamps):

| Media Type | Destination |
| --- | --- |
| Regular videos + sidecars (`.xml`, `.lrv`, `.thm`, `.srt`, `.xmp`, etc.) | `01_source_files/00_video/<MM>/<DD>/` |
| Insta360 videos (`.insv`, `VID_*_00_001.*`, `PRO_VID_*`) + sidecars | `01_source_files/03_360_video/<MM>/<DD>/` |
| Photos (RAW, JPG, HEIC, PNG, etc.) + sidecars (`.xmp`, `.aae`) | `01_source_files/02_photo/<MM>/<DD>/<FILE_TYPE>/` |

Example output paths:
- `01_source_files/00_video/10/23/C0001.MP4` + `C0001M01.XML`
- `01_source_files/03_360_video/10/23/VID_20261023_143210_00_001.insv` + `LRV_20261023_143210_01_001.lrv`
- `01_source_files/02_photo/10/23/ARW/DSC00123.ARW` + `DSC00123.XMP`
- `01_source_files/02_photo/10/23/JPG/DSC00123.JPG`

### Terminal Display

While crawling source folders and reading metadata, a live spinner shows progress:

```text
⠋ Scanning… 12 dirs · 18 videos · 64 photos · DCIM/100MSDCF
⠸ Reading metadata… 45/82 · DSC00123.ARW
```

During the transfer, `import_media.py` displays file counts by type, a scrolling activity feed of recent and currently copying files, and a real-time byte/file progress bar:

```text
shootkit · import_media
Project: /Users/sadmin/my_project

Found (20 files · 18.42 GB)
  Videos         2  (MKV: 1, MP4: 1)
  360 Videos     1  (INSV: 1)
  Photos        10  (ARW: 5, JPG: 5)
  Metadata       7  (LRV: 1, XML: 1, XMP: 5)

┌─ Copying Files ──────────────────────────────────────────────────────────────┐
│ ✓ COPY  C0001.MP4 -> 01_source_files/00_video/10/23/C0001.MP4                │
│ ✓ COPY  C0001M01.XML -> 01_source_files/00_video/10/23/C0001M01.XML          │
│ · SKIP  DSC00123.ARW -> 01_source_files/02_photo/10/23/ARW/DSC00123.ARW      │
│ ⠋ COPY  VID_20261023_143210_00_001.insv -> 01_source_files/03_360_vi… (64%)  │
└──────────────────────────────────────────────────────────────────────────────┘
[████████████████████░░░░░░░░░░]  68.4% · 12/20 files · 12.60 GB/18.42 GB · 412.0 MB/s · 00:31
```

When finished, it prints a summary broken down by media type and extension:

```text
Summary (copied 19 · skipped 1 · in 00:44)
  Videos      2 copied               (MKV: 1, MP4: 1)
  360 Videos  1 copied               (INSV: 1)
  Photos      9 copied, 1 skipped    (ARW: 5, JPG: 5)
  Metadata    7 copied               (LRV: 1, XML: 1, XMP: 5)
```

### Options

```bash
./import_media.py --dry-run -v /Volumes/SD_CARD        # Preview copies and detected date sources
./import_media.py --videos-only /Volumes/SD_CARD       # Only import videos (regular + 360)
./import_media.py --photos-only /Volumes/SD_CARD       # Only import photos
./import_media.py --date-priority filename /path/src   # Choices: auto (default), filename, metadata, earliest
./import_media.py --move /path/src                     # Move instead of copy
./import_media.py --force /path/src                    # Force copy from scratch, overwriting existing files
./import_media.py --no-recursive /path/src             # Only search the top-level folder
./import_media.py --plain /path/src                    # Plain output without live progress UI
./import_media.py -p /path/to/project /path/src        # Target a specific project directory
```

### Resumable Transfers

Transfers are resumable by default:

- Every file is staged into a hidden `.<filename>.part` file and atomically renamed into place only once 100% written.
- If a run is interrupted (`Ctrl+C`, disconnected drive, sleep/crash), the `.part` file is kept. Re-running the same command verifies the existing prefix bytes and resumes from where it left off (also recovers truncated partial files left directly at the destination). Corrupted partial files are automatically discarded and restarted from byte 0.
- Every run scans the source folder(s) fresh, so newly added files (even with earlier shoot dates) are always picked up while already-copied files are skipped.
- Colliding files with different contents are safely renamed (`_1`, `_2`, …) instead of overwritten.
- Pass `-f` / `--force` to ignore existing/partial files and re-copy everything from scratch (atomically overwriting existing destinations).

## Requirements

- Python 3.9+ (uses only the standard library; automatically uses `exiftool`, `ffprobe`, or macOS `sips`/`mdls` if available)
