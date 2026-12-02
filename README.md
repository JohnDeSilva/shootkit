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

Example output:
- `01_source_files/00_video/10/23/C0001.MP4` + `C0001M01.XML`
- `01_source_files/03_360_video/10/23/VID_20261023_143210_00_001.insv` + `LRV_20261023_143210_01_001.lrv`
- `01_source_files/02_photo/10/23/ARW/DSC00123.ARW` + `DSC00123.XMP`
- `01_source_files/02_photo/10/23/JPG/DSC00123.JPG`

### Options

```bash
./import_media.py --dry-run -v /Volumes/SD_CARD        # Preview copies and detected date sources
./import_media.py --videos-only /Volumes/SD_CARD       # Only import videos (regular + 360)
./import_media.py --photos-only /Volumes/SD_CARD       # Only import photos
./import_media.py --date-priority filename /path/src   # Choices: auto (default), filename, metadata, earliest
./import_media.py --move /path/src                     # Move instead of copy
./import_media.py --no-recursive /path/src             # Only search the top-level folder
./import_media.py --plain /path/src                    # Plain output without live progress UI
./import_media.py -p /path/to/project /path/src        # Target a specific project directory
```

Re-running on the same source skips identical files already in the destination and safely renames colliding files with different contents instead of overwriting.

## Requirements

- Python 3.9+ (uses only the standard library; automatically uses `exiftool`, `ffprobe`, or macOS `sips`/`mdls` if available)
