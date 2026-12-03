# ShootKit

Templates and scripts for photography, cinematography, and videography workflows.

> [!NOTE]
> Templates and scripts are subject to change based on my whims.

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
├── import_media.py
└── import_media.toml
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

During the transfer, `import_media.py` displays live per-type completed counts and sizes, a scrolling activity feed of recent and currently copying files, and a real-time byte/file progress bar:

```text
shootkit · import_media
Project: /Users/sadmin/my_project
Config:  import_media.toml

  Videos          1/2    4.20 GB / 8.50 GB    (MKV: 1/1 · 2.10 GB, MP4: 0/1 · 6.40 GB)
  360 Videos      0/1        0 B / 6.20 GB    (INSV: 0/1 · 6.20 GB)
  Photos        10/10    3.42 GB / 3.42 GB    (ARW: 5/5 · 3.10 GB, JPG: 5/5 · 327.7 MB)
  Metadata        6/7   256.0 KB / 300.0 KB   (LRV: 0/1 · 44.0 KB, XML: 1/1 · 2.1 KB, XMP: 5/5 · 253.9 KB)

┌─ Copying Files ──────────────────────────────────────────────────────────────┐
│ ✓ COPY   C0001.MP4 -> 01_source_files/00_video/10/23/C0001.MP4               │
│ ✓ COPY   C0001M01.XML -> 01_source_files/00_video/10/23/C0001M01.XML         │
│ · SKIP   DSC00123.ARW -> 01_source_files/02_photo/10/23/ARW/DSC00123.ARW     │
│ ⠋ COPY   VID_20261023_143210_00_001.insv -> 01_source_files/03_360_v… (64%)  │
└──────────────────────────────────────────────────────────────────────────────┘
[████████████████████░░░░░░░░░░]  68.4% · 17/20 files · 12.60 GB/18.42 GB · 412.0 MB/s · 00:31
```

When finished, it prints a summary broken down by media type, completed count, size, and extension:

```text
Summary (copied 19 · skipped 1 · 18.42 GB · in 00:44)
  Videos          2/2    8.50 GB  2 copied               (MKV: 1/1 · 2.10 GB, MP4: 1/1 · 6.40 GB)
  360 Videos      1/1    6.20 GB  1 copied               (INSV: 1/1 · 6.20 GB)
  Photos        10/10    3.42 GB  9 copied, 1 skipped    (ARW: 5/5 · 3.10 GB, JPG: 5/5 · 327.7 MB)
  Metadata        7/7   300.0 KB  7 copied               (LRV: 1/1 · 44.0 KB, XML: 1/1 · 2.1 KB, XMP: 5/5 · 253.9 KB)
```

### Arguments

```bash
./import_media.py [options] <source_folder> [more_source_folders ...]
```

| Argument | Default | Description |
| --- | --- | --- |
| `sources` | *(required unless `--init-config`, `--verify`, `--verify-full`, or `--remove-orphans`)* | One or more source folders to search for media files and associated metadata. |
| `-p`, `--project PATH` | Current working directory | Project folder that all `destination` paths are resolved relative to. |
| `-c`, `--config PATH` | `<project>/import_media.toml` | Path to a TOML config file (checks `<project>/import_media.toml`, then `<script_dir>/import_media.toml`, then falls back to built-in defaults). |
| `--init-config` | `false` | Generate a commented default `import_media.toml` (at `--config` or `<project>/import_media.toml`) and exit. Combine with `-f` / `--force` to overwrite an existing config. |
| `-n`, `--dry-run` | `false` | Preview what would be copied, resumed, skipped, or removed (`--remove-orphans`) without modifying files. |
| `--no-recursive` | `false` | Only search the top level of each source folder (overrides `recursive` in config). |
| `--move` | `false` | Move files instead of copying them (resumable across devices; source is deleted only after atomic completion). |
| `-f`, `--force` | `false` | Force copy all files from scratch, ignoring `.part` files and atomically overwriting existing destinations. |
| `--verify` | `false` | Verify that all files from `sources` (or all entries in `.import_media_manifest.json` if no sources are passed) exist at their destinations with matching sizes and no leftover `.part` files, then exit (`0` = OK, `1` = issues found). |
| `--verify-full` | `false` | Same completeness check as `--verify`, plus full 100% `BLAKE2b` checksum verification of every file, then exit (`0` = OK, `1` = issues found). |
| `--remove-orphans` | `false` | Remove orphaned `.*.part` staging files from the project's destination folders (supports `-n` / `--dry-run`, `--videos-only`, and `--photos-only`) and exit. |
| `--videos-only` | `false` | Only import, verify, or clean up video files (regular + 360) and their sidecars. Mutually exclusive with `--photos-only`. |
| `--photos-only` | `false` | Only import, verify, or clean up photo files and their sidecars. Mutually exclusive with `--videos-only`. |
| `--date-priority MODE` | `auto` *(or config value)* | How to resolve shoot date when both filename date and metadata/created time exist: `auto`, `filename`, `metadata`, or `earliest`. |
| `--sort ORDER` | `smallest` *(or config value)* | Bundle transfer order (primary file + sidecars kept together): `smallest`, `largest`, `date`, or `default`. |
| `--scroll-lines N` | `10` *(or config value)* | Max number of recent/active files shown in the live scrolling box (integer `>= 1`). |
| `--plain` | `false` | Disable the live progress bar/spinner and print plain line-by-line output. |
| `-v`, `--verbose` | `false` *(or config value)* | Display destination paths for each file type in the header and show each file's detected shoot date and metadata source. |
| `-h`, `--help` | — | Show CLI help and exit. |

Examples:

```bash
./import_media.py --dry-run -v /Volumes/SD_CARD        # Preview copies, destination paths, and detected date sources
./import_media.py --videos-only /Volumes/SD_CARD       # Only import videos (regular + 360)
./import_media.py --photos-only /Volumes/SD_CARD       # Only import photos
./import_media.py --date-priority filename /path/src   # Prefer filename date over metadata
./import_media.py --sort largest --scroll-lines 15 /path/src  # Copy largest bundles first with 15 visible lines
./import_media.py --move /Volumes/SD_CARD              # Move files instead of copying
./import_media.py --verify /Volumes/SD_CARD            # Fast completeness check (presence, size, no .part files)
./import_media.py --verify-full /Volumes/SD_CARD       # Full BLAKE2b checksum verification against source/manifest
./import_media.py --verify-full                        # Verify all files recorded in .import_media_manifest.json
./import_media.py --remove-orphans --dry-run           # Preview orphaned .part files in the project
./import_media.py --remove-orphans                     # Delete orphaned .part files from destination folders
./import_media.py --force /path/src                    # Re-copy everything from scratch
./import_media.py --init-config                        # Generate a commented default import_media.toml
./import_media.py -p /path/to/project -c custom.toml /path/src  # Use a specific project directory and config file
```

### Configuration (`import_media.toml`)

General import behavior, file extensions, destination folders, and folder structure formatting are configured in `project_template/import_media.toml`. When `-c` / `--config` is not passed, `import_media.py` checks `<project>/import_media.toml`, then `import_media.toml` next to the script, and otherwise falls back to built-in defaults. Generate a commented starter config anytime with `./import_media.py --init-config` (add `-f` / `--force` to overwrite an existing file, or `-c path/to/custom.toml` to write to a custom path).

#### `[general]`

CLI flags override these settings when explicitly passed:

| Key | Default | Values | CLI Override | Description |
| --- | --- | --- | --- | --- |
| `date_priority` | `"auto"` | `"auto"`, `"filename"`, `"metadata"`, `"earliest"` | `--date-priority` | How to resolve shoot date when both filename date and metadata/created time exist. |
| `sort_order` | `"smallest"` | `"smallest"`, `"largest"`, `"date"`, `"default"` | `--sort` | Transfer order for media bundles (primary file + sidecars kept together). |
| `recursive` | `true` | `true` / `false` | `--no-recursive` | Search subdirectories inside source folders. |
| `verbose` | `false` | `true` / `false` | `-v` / `--verbose` | Always show destination paths per file type in the header and each file's detected shoot date and metadata source. |
| `scroll_lines` | `10` | Integer `>= 1` | `--scroll-lines` | Max number of recent/active files shown in the live scrolling box. |
| `post_verify` | `"none"` | `"none"`, `"fast"`, `"full"` | — | Automatically run fast (`"fast"`) or full `BLAKE2b` (`"full"`) verification immediately after a transfer completes. |

#### `[types.<name>]`

Built-in sections are `[types.video]`, `[types.video_360]`, and `[types.photo]`. Any omitted section or key inherits its built-in default.

| Key | Required | Description |
| --- | --- | --- |
| `label` | No | Display name used in headers, live progress, and summary (e.g., `"Videos"`, `"360 Videos"`, `"Photos"`; custom types default to the title-cased section name). |
| `destination` | Custom types | Target folder relative to the project folder, which defaults to the directory the script is run from or can be set via `-p` / `--project` (e.g., `"01_source_files/00_video"`). |
| `folder_format` | No | Subfolder template relative to `destination` using `{year}`, `{month}`, `{day}`, `{date}`, `{file_type}` (uppercase ext), or `{ext}` (lowercase ext). Set to `""` to place files directly in `destination`. Defaults to `"{month}/{day}"` (`"{month}/{day}/{file_type}"` for `photo`). |
| `extensions` | Custom types | List of primary file extensions (case-insensitive, with or without leading `.`). |
| `raw_extensions` | No | List of RAW photo extensions (e.g., `[".arw", ".cr3", ".dng"]`). Processed before `extensions` in the same folder so bare-stem `.xmp` sidecars stay paired with the RAW file. |
| `sidecar_extensions` | No | List of sidecar/metadata extensions paired with matching primary files and copied into the same destination folder. |
| `detect_insta360_naming` | No | Boolean (`[types.video_360]`, default `true`). Routes Insta360 MP4 clips (`VID_YYYYMMDD_HHMMSS_00_001.mp4`, `PRO_VID_*`) and videos paired with `.lrv`/`.insprj` sidecars to `video_360`. |

You can also add custom `[types.<name>]` sections by providing at least `destination` and `extensions`:

```toml
[types.audio]
label = "Audio"
destination = "01_source_files/01_audio"
folder_format = "{month}/{day}"
extensions = [".wav", ".aif", ".mp3", ".flac"]
sidecar_extensions = [".xml"]
```

### Resumable Transfers & Verification

Transfers are resumable by default and tracked in a hidden per-file manifest:

- Every file is staged into a hidden `.<filename>.part` file, hashed inline with `BLAKE2b` as chunks stream (zero extra read pass), and atomically renamed into place only once 100% written.
- Completed transfers are recorded in `<project>/.import_media_manifest.json` keyed by destination relative path (saved atomically in checkpoints and on exit/`Ctrl+C`), so importing multiple SD cards even when mounted at the same path (e.g. `/Volumes/Untitled`) preserves every file's manifest record. Restarting an interrupted transfer uses the manifest to skip metadata parsing and disk reads for already-completed files, automatically falling back to content verification if a source file changed, a destination file is missing, or config routing changed.
- If a run is interrupted (`Ctrl+C`, disconnected drive, sleep/crash), the `.part` file is kept. Re-running the same command verifies the existing prefix bytes and resumes from where it left off (also recovers truncated partial files left directly at the destination). Corrupted partial files are automatically discarded and restarted from byte 0. To discard leftover `.part` files you no longer plan to resume, run `./import_media.py --remove-orphans` (preview first with `--dry-run`).
- Colliding files with different contents are safely renamed (`_1`, `_2`, …) instead of overwritten.
- Pass `-f` / `--force` to ignore existing/partial files and manifest entries, re-copying everything from scratch (atomically overwriting existing destinations).
- Run `--verify` (fast presence/size/no-`.part` check) or `--verify-full` (100% `BLAKE2b` integrity check) anytime, or set `post_verify = "fast"` / `"full"` under `[general]` in `import_media.toml` to verify automatically after every transfer.

## Requirements

- **Runtime**: [`uv`](https://docs.astral.sh/uv/) (runs the script directly via `#!/usr/bin/env -S uv run --script` with Python 3.11+ and standard library only) — or invoke directly with `python3.11+ import_media.py`. Automatically uses `exiftool`, `ffprobe`, or macOS `sips`/`mdls` if available.

## Development

Development tooling, linting, typechecking, and tests live in `dev/` and are managed with [`uv`](https://docs.astral.sh/uv/) and `make`.

### Development Requirements

- [`uv`](https://docs.astral.sh/uv/) (automatically provisions Python 3.11+ and installs `ruff`, `tombi`, `mypy`, and `pytest` from `dev/pyproject.toml`)
- `make`

### Running Lint & Tests

```bash
make -C dev lint    # Run ruff (Python lint), tombi (TOML lint & format check), and mypy --strict
make -C dev test    # Run the automated test suite with pytest via uv
make -C dev check   # Run both lint and test
```

*(You can also `cd dev` and run `make lint`, `make test`, or `make check` directly.)*
