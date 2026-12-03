"""Automated test suite for project_template/import_media.py."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import pty
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_DIR = REPO_ROOT / "project_template"
MAC_EPOCH_OFFSET = 2082844800
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def make_box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def make_mp4_with_mvhd(dt_utc: datetime) -> bytes:
    qt_time = int(dt_utc.timestamp()) + MAC_EPOCH_OFFSET
    mvhd_payload = struct.pack(">I4I", 0, qt_time, qt_time, 1000, 5000) + b"\x00" * 80
    ftyp = make_box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    mdat = make_box(b"mdat", b"\x00" * 128)
    moov = make_box(b"moov", make_box(b"mvhd", mvhd_payload))
    return ftyp + mdat + moov


def make_mov_with_qt_creationdate(iso_str: str) -> bytes:
    key_bytes = b"com.apple.quicktime.creationdate"
    key_entry = struct.pack(">I4s", 8 + len(key_bytes), b"mdta") + key_bytes
    keys_box = make_box(b"keys", struct.pack(">II", 0, 1) + key_entry)
    data_box = make_box(b"data", struct.pack(">II", 1, 0) + iso_str.encode("utf-8"))
    item_box = make_box(struct.pack(">I", 1), data_box)
    ilst_box = make_box(b"ilst", item_box)
    meta_box = make_box(b"meta", struct.pack(">I", 0) + keys_box + ilst_box)
    moov = make_box(b"moov", meta_box)
    ftyp = make_box(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
    return ftyp + moov


def make_mkv_with_date_utc(dt_utc: datetime) -> bytes:
    matroska_epoch = datetime(2001, 1, 1, tzinfo=UTC)
    ns = int((dt_utc - matroska_epoch).total_seconds() * 1_000_000_000)
    date_elem = b"\x44\x61\x88" + ns.to_bytes(8, "big", signed=True)
    info_elem = b"\x15\x49\xa9\x66" + bytes([0x80 | len(date_elem)]) + date_elem
    seg_elem = b"\x18\x53\x80\x67" + bytes([0x80 | len(info_elem)]) + info_elem
    ebml_elem = b"\x1a\x45\xdf\xa3\x80"
    return ebml_elem + seg_elem


def make_tiff_with_exif(exif_date: str, endian: str = "<") -> bytes:
    dt_bytes = (exif_date + "\x00").encode("ascii")
    ifd0_off = 8
    exif_off = 8 + 18
    str_off = exif_off + 18
    bom = b"II" if endian == "<" else b"MM"
    return (
        bom
        + struct.pack(endian + "HI", 42, ifd0_off)
        + struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x8769, 4, 1, exif_off)
        + struct.pack(endian + "I", 0)
        + struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x9003, 2, len(dt_bytes), str_off)
        + struct.pack(endian + "I", 0)
        + dt_bytes
    )


def make_jpeg_with_exif(exif_date: str, endian: str = ">") -> bytes:
    tiff = make_tiff_with_exif(exif_date, endian=endian)
    app1_payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload
    return b"\xff\xd8" + app1 + b"\xff\xd9"


class ImportMediaTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.proj = self.tmp_path / "project"
        shutil.copytree(TEMPLATE_DIR, self.proj)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_import(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["./import_media.py", *args],
            cwd=cwd or self.proj,
            capture_output=True,
            text=True,
            check=False,
        )


class TestRoutingAndMetadata(ImportMediaTestBase):
    def test_videos_360_and_photos_routing(self) -> None:
        src = self.tmp_path / "sd_card"
        sony_dir = src / "PRIVATE" / "M4ROOT" / "CLIP"
        gopro_dir = src / "DCIM" / "100GOPRO"
        insta_dir = src / "DCIM" / "Camera01"
        photo_dir = src / "DCIM" / "100MSDCF"
        iphone_dir = src / "iPhone"
        for d in (sony_dir, gopro_dir, insta_dir, photo_dir, iphone_dir):
            d.mkdir(parents=True)

        # Sony MP4 + M01.XML + unrelated MEDIAPRO.XML + AppleDouble junk
        (sony_dir / "C0001.MP4").write_bytes(b"fake sony mp4")
        (sony_dir / "C0001M01.XML").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.00">\n'
            '  <CreationDate value="2026-10-23T23:45:00-07:00"/>\n'
            "</NonRealTimeMeta>\n",
            encoding="utf-8",
        )
        (sony_dir / "MEDIAPRO.XML").write_text("<root/>", encoding="utf-8")
        (sony_dir / "._C0001.MP4").write_bytes(b"appledouble")

        # GoPro MP4 (mvhd) + GL LRV + THM
        (gopro_dir / "GX010123.MP4").write_bytes(
            make_mp4_with_mvhd(datetime(2026, 3, 5, 18, 0, 0, tzinfo=UTC))
        )
        (gopro_dir / "GL010123.LRV").write_bytes(b"gopro lrv")
        (gopro_dir / "GX010123.THM").write_bytes(b"gopro thm")

        # QuickTime MOV (explicit timezone) + MKV (DateUTC)
        (gopro_dir / "qt_clip.mov").write_bytes(make_mov_with_qt_creationdate("2026-07-04T23:30:00-0700"))
        (gopro_dir / "qt_clip.mov.xmp").write_text("<xmp/>", encoding="utf-8")
        (gopro_dir / "render.mkv").write_bytes(
            make_mkv_with_date_utc(datetime(2026, 11, 9, 18, 0, 0, tzinfo=UTC))
        )
        (gopro_dir / "render.xml").write_text("<meta/>", encoding="utf-8")

        # Insta360 dual-lens .insv + _01_/_11_ LRV + PRO_VID MP4 + Android MP4 control
        (insta_dir / "VID_20261023_143210_00_001.insv").write_bytes(b"lens 00")
        (insta_dir / "VID_20261023_143210_10_001.insv").write_bytes(b"lens 10")
        (insta_dir / "LRV_20261023_143210_01_001.lrv").write_bytes(b"lrv 01")
        (insta_dir / "LRV_20261023_143210_11_001.lrv").write_bytes(b"lrv 11")
        (insta_dir / "PRO_VID_20260815_091500_00_002.mp4").write_bytes(b"pro mp4")
        (insta_dir / "PRO_LRV_20260815_091500_01_002.lrv").write_bytes(b"pro lrv")
        (insta_dir / "VID_20260601_120000.mp4").write_bytes(
            make_mp4_with_mvhd(datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC))
        )

        # Sony RAW + JPG + bare XMP (pairs with ARW) + double-ext JPG.xmp
        (photo_dir / "DSC00123.ARW").write_bytes(make_tiff_with_exif("2026:10:23 14:32:10", endian="<"))
        (photo_dir / "DSC00123.JPG").write_bytes(make_jpeg_with_exif("2026:10:23 14:32:10", endian=">"))
        (photo_dir / "DSC00123.XMP").write_text("<xmp/>", encoding="utf-8")
        (photo_dir / "DSC00123.JPG.xmp").write_text("<xmp/>", encoding="utf-8")

        # iPhone Live Photo (HEIC + MOV + AAE -> AAE stays with HEIC)
        heic = iphone_dir / "IMG_0042.HEIC"
        heic.write_bytes(b"heic")
        jul12 = datetime(2026, 7, 12, 12, 0, 0).timestamp()
        os.utime(heic, (jul12, jul12))
        (iphone_dir / "IMG_0042.AAE").write_text("<plist/>", encoding="utf-8")
        (iphone_dir / "IMG_0042.MOV").write_bytes(
            make_mp4_with_mvhd(datetime(2026, 7, 12, 18, 0, 0, tzinfo=UTC))
        )

        res = self.run_import("-v", str(src))
        self.assertEqual(res.returncode, 0, res.stderr)

        expected = [
            "01_source_files/00_video/10/23/C0001.MP4",
            "01_source_files/00_video/10/23/C0001M01.XML",
            "01_source_files/00_video/03/05/GX010123.MP4",
            "01_source_files/00_video/03/05/GL010123.LRV",
            "01_source_files/00_video/03/05/GX010123.THM",
            "01_source_files/00_video/07/04/qt_clip.mov",
            "01_source_files/00_video/07/04/qt_clip.mov.xmp",
            "01_source_files/00_video/11/09/render.mkv",
            "01_source_files/00_video/11/09/render.xml",
            "01_source_files/00_video/06/01/VID_20260601_120000.mp4",
            "01_source_files/00_video/07/12/IMG_0042.MOV",
            "01_source_files/03_360_video/10/23/VID_20261023_143210_00_001.insv",
            "01_source_files/03_360_video/10/23/VID_20261023_143210_10_001.insv",
            "01_source_files/03_360_video/10/23/LRV_20261023_143210_01_001.lrv",
            "01_source_files/03_360_video/10/23/LRV_20261023_143210_11_001.lrv",
            "01_source_files/03_360_video/08/15/PRO_VID_20260815_091500_00_002.mp4",
            "01_source_files/03_360_video/08/15/PRO_LRV_20260815_091500_01_002.lrv",
            "01_source_files/02_photo/10/23/ARW/DSC00123.ARW",
            "01_source_files/02_photo/10/23/ARW/DSC00123.XMP",
            "01_source_files/02_photo/10/23/JPG/DSC00123.JPG",
            "01_source_files/02_photo/10/23/JPG/DSC00123.JPG.xmp",
            "01_source_files/02_photo/07/12/HEIC/IMG_0042.HEIC",
            "01_source_files/02_photo/07/12/HEIC/IMG_0042.AAE",
        ]
        for rel in expected:
            self.assertTrue((self.proj / rel).is_file(), f"Missing {rel}")

        all_copied = [
            p.name for p in (self.proj / "01_source_files").rglob("*") if p.is_file() and not p.name.startswith(".")
        ]
        self.assertNotIn("MEDIAPRO.XML", all_copied)
        self.assertNotIn("._C0001.MP4", all_copied)
        self.assertEqual(len(all_copied), len(expected))

        # Self-exclusion when running against '.'
        self_run = self.run_import(".")
        self.assertEqual(self_run.returncode, 0)
        self.assertIn("No media files found.", self_run.stdout)


class TestDatePriorityAndFilenameDates(ImportMediaTestBase):
    def test_filename_dates_and_date_priority_modes(self) -> None:
        src = self.tmp_path / "dates"
        src.mkdir()

        (src / "Screenshot 2026-08-15 at 2.30.00 PM.png").write_bytes(b"png")
        (src / "DJI_20260612143022_0001_D.MP4").write_bytes(b"dji")
        (src / "02-14-2026_valentine.jpg").write_bytes(b"jpg")
        (src / "2026-03-10_reencoded.mp4").write_bytes(
            make_mp4_with_mvhd(datetime(2026, 11, 30, 18, 0, 0, tzinfo=UTC))
        )
        (src / "PXL_20261024_021500123.jpg").write_bytes(make_jpeg_with_exif("2026:10:23 19:15:00"))

        bad = src / "clip_20260230.mkv"
        bad.write_bytes(b"bad")
        jul20 = datetime(2026, 7, 20, 12, 0, 0).timestamp()
        os.utime(bad, (jul20, jul20))

        # Auto mode
        r_auto = self.run_import(str(src))
        self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
        screenshot_dst = self.proj / "01_source_files/02_photo/08/15/PNG/Screenshot 2026-08-15 at 2.30.00 PM.png"
        self.assertTrue(screenshot_dst.is_file())
        self.assertTrue((self.proj / "01_source_files/00_video/06/12/DJI_20260612143022_0001_D.MP4").is_file())
        self.assertTrue((self.proj / "01_source_files/02_photo/02/14/JPG/02-14-2026_valentine.jpg").is_file())
        self.assertTrue((self.proj / "01_source_files/00_video/03/10/2026-03-10_reencoded.mp4").is_file())
        self.assertTrue((self.proj / "01_source_files/02_photo/10/23/JPG/PXL_20261024_021500123.jpg").is_file())
        self.assertTrue((self.proj / "01_source_files/00_video/07/20/clip_20260230.mkv").is_file())

        # --date-priority filename
        proj_fn = self.tmp_path / "proj_fn"
        shutil.copytree(TEMPLATE_DIR, proj_fn)
        r_fn = self.run_import("--date-priority", "filename", str(src), cwd=proj_fn)
        self.assertEqual(r_fn.returncode, 0, r_fn.stderr)
        self.assertTrue((proj_fn / "01_source_files/02_photo/10/24/JPG/PXL_20261024_021500123.jpg").is_file())

        # --date-priority metadata
        proj_md = self.tmp_path / "proj_md"
        shutil.copytree(TEMPLATE_DIR, proj_md)
        r_md = self.run_import("--date-priority", "metadata", str(src), cwd=proj_md)
        self.assertEqual(r_md.returncode, 0, r_md.stderr)
        self.assertTrue((proj_md / "01_source_files/00_video/11/30/2026-03-10_reencoded.mp4").is_file())


class TestResumableAndForce(ImportMediaTestBase):
    def test_resume_partial_corrupt_new_files_and_force(self) -> None:
        src = self.tmp_path / "card"
        src.mkdir()

        big_data = os.urandom(4 * 1024 * 1024)
        corrupt_data = os.urandom(4 * 1024 * 1024)
        trunc_data = os.urandom(3 * 1024 * 1024)
        other_data = os.urandom(512 * 1024)

        (src / "2026-10-23_big.mp4").write_bytes(big_data)
        (src / "2026-10-23_corrupt.mp4").write_bytes(corrupt_data)
        (src / "2026-10-23_trunc.mp4").write_bytes(trunc_data)
        (src / "2026-10-23_other.mp4").write_bytes(other_data)

        dest_dir = self.proj / "01_source_files" / "00_video" / "10" / "23"
        dest_dir.mkdir(parents=True)

        part_big = dest_dir / ".2026-10-23_big.mp4.part"
        part_big.write_bytes(big_data[: 2_000_000])

        part_corrupt = dest_dir / ".2026-10-23_corrupt.mp4.part"
        bad_prefix = bytearray(corrupt_data[: 2_000_000])
        bad_prefix[-1] ^= 0xFF
        part_corrupt.write_bytes(bytes(bad_prefix))

        (dest_dir / "2026-10-23_trunc.mp4").write_bytes(trunc_data[: 1_000_000])
        existing_other = os.urandom(256 * 1024)
        (dest_dir / "2026-10-23_other.mp4").write_bytes(existing_other)

        r1 = self.run_import(str(src))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("resumed 2", r1.stdout)
        self.assertEqual((dest_dir / "2026-10-23_big.mp4").read_bytes(), big_data)
        self.assertFalse(part_big.exists())
        self.assertEqual((dest_dir / "2026-10-23_corrupt.mp4").read_bytes(), corrupt_data)
        self.assertFalse(part_corrupt.exists())
        self.assertEqual((dest_dir / "2026-10-23_trunc.mp4").read_bytes(), trunc_data)
        self.assertEqual((dest_dir / "2026-10-23_other.mp4").read_bytes(), existing_other)
        self.assertEqual((dest_dir / "2026-10-23_other_1.mp4").read_bytes(), other_data)

        # Add new files between runs
        new_old = os.urandom(64 * 1024)
        new_photo = os.urandom(32 * 1024)
        (src / "2026-08-01_earlier.mp4").write_bytes(new_old)
        (src / "2026-11-15_pic.arw").write_bytes(new_photo)

        r2 = self.run_import(str(src))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("copied 2", r2.stdout)
        self.assertIn("skipped 4", r2.stdout)
        self.assertEqual((self.proj / "01_source_files/00_video/08/01/2026-08-01_earlier.mp4").read_bytes(), new_old)
        self.assertEqual((self.proj / "01_source_files/02_photo/11/15/ARW/2026-11-15_pic.arw").read_bytes(), new_photo)

        # Force copy overwrites cleanly
        updated_big = os.urandom(4 * 1024 * 1024)
        (src / "2026-10-23_big.mp4").write_bytes(updated_big)
        r3 = self.run_import("--force", str(src))
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("copied 6", r3.stdout)
        self.assertIn("skipped 0", r3.stdout)
        self.assertEqual((dest_dir / "2026-10-23_big.mp4").read_bytes(), updated_big)
        self.assertEqual((dest_dir / "2026-10-23_other.mp4").read_bytes(), other_data)


class TestTomlConfigAndSorting(ImportMediaTestBase):
    def test_defaults_when_no_toml_and_init_config(self) -> None:
        toml_path = self.proj / "import_media.toml"
        template_text = toml_path.read_text(encoding="utf-8")
        toml_path.unlink()

        src = self.tmp_path / "card"
        src.mkdir()
        (src / "2026-10-23_clip.mp4").write_bytes(b"mp4")

        r1 = self.run_import(str(src))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("Config:  defaults", r1.stdout)

        r_init = self.run_import("--init-config")
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        self.assertEqual(toml_path.read_text(encoding="utf-8"), template_text)

        # Refuses overwrite without --force
        r_dup = self.run_import("--init-config")
        self.assertEqual(r_dup.returncode, 1)

        # Overwrites with --force
        r_force = self.run_import("--init-config", "--force")
        self.assertEqual(r_force.returncode, 0, r_force.stderr)

    def test_custom_toml_and_bundle_sorting(self) -> None:
        src = self.tmp_path / "card"
        src.mkdir()
        (src / "2026-10-20_huge.mp4").write_bytes(b"a" * 300_000)
        (src / "2026-10-20_huge.xml").write_text("<m/>", encoding="utf-8")
        (src / "2026-10-25_med.arw").write_bytes(b"b" * 100_000)
        (src / "2026-10-25_med.xmp").write_text("<x/>", encoding="utf-8")
        (src / "2026-10-23_tiny.jpg").write_bytes(b"c" * 10_000)
        (src / "2026-10-23_boom.wav").write_bytes(b"d" * 20_000)

        def dry_order(*extra: str) -> list[str]:
            r = self.run_import("--dry-run", *extra, str(src))
            self.assertEqual(r.returncode, 0, r.stderr)
            out: list[str] = []
            for ln in r.stdout.splitlines():
                if "COPY" in ln and "->" in ln:
                    out.append(ln.split("COPY", 1)[1].strip().split(" -> ")[0].strip())
            return out

        self.assertEqual(
            dry_order(),
            [
                "2026-10-23_tiny.jpg",
                "2026-10-25_med.arw",
                "2026-10-25_med.xmp",
                "2026-10-20_huge.mp4",
                "2026-10-20_huge.xml",
            ],
        )
        self.assertEqual(
            dry_order("--sort", "largest"),
            [
                "2026-10-20_huge.mp4",
                "2026-10-20_huge.xml",
                "2026-10-25_med.arw",
                "2026-10-25_med.xmp",
                "2026-10-23_tiny.jpg",
            ],
        )

        # Custom config with custom [types.audio], folder_format, and verbose = true
        custom = self.proj / "custom.toml"
        custom.write_text(
            '[general]\nsort_order = "date"\nverbose = true\n\n'
            '[types.audio]\nlabel = "Audio"\ndestination = "01_source_files/01_audio"\n'
            'folder_format = "{date}"\nextensions = [".wav"]\n',
            encoding="utf-8",
        )
        r_custom = self.run_import("-c", str(custom), str(src))
        self.assertEqual(r_custom.returncode, 0, r_custom.stderr)
        self.assertTrue((self.proj / "01_source_files/01_audio/2026-10-23/2026-10-23_boom.wav").is_file())
        # verbose = true in TOML prints resolved destination paths for all types in header
        self.assertIn(f"{self.proj / '01_source_files/00_video'}/{{month}}/{{day}}", r_custom.stdout)
        self.assertIn(f"{self.proj / '01_source_files/03_360_video'}/{{month}}/{{day}}", r_custom.stdout)
        self.assertIn(f"{self.proj / '01_source_files/02_photo'}/{{month}}/{{day}}/{{file_type}}", r_custom.stdout)
        self.assertIn(f"{self.proj / '01_source_files/01_audio'}/{{date}}", r_custom.stdout)
        self.assertIn("[2026-10-23 via filename]", r_custom.stdout)

        # Invalid --scroll-lines fails cleanly
        r_bad_sl = self.run_import("--scroll-lines", "0", str(src))
        self.assertEqual(r_bad_sl.returncode, 1)
        self.assertIn("--scroll-lines must be >= 1", r_bad_sl.stderr)


class TestLivePtyDisplay(ImportMediaTestBase):
    def test_pty_progress_bar_alignment_and_no_eta(self) -> None:
        src = self.tmp_path / "card"
        src.mkdir()
        (src / "2026-10-23_clip.mp4").write_bytes(b"\x00" * (1024 * 1024))
        for i in range(1, 7):
            (src / f"2026-10-23_photo_{i:02d}.arw").write_bytes(b"\x01" * 256_000)

        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            ["./import_media.py", "--scroll-lines", "3", str(src)],
            cwd=self.proj,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=dict(os.environ, COLUMNS="90", LINES="30"),
            close_fds=True,
        )
        os.close(slave_fd)
        chunks: list[bytes] = []
        while True:
            rlist, _, _ = select.select([master_fd], [], [], 0.5)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                    if not data:
                        break
                    chunks.append(data)
                except OSError:
                    break
            elif proc.poll() is not None:
                break
        os.close(master_fd)
        self.assertEqual(proc.wait(), 0)

        raw = b"".join(chunks).decode("utf-8", errors="replace")
        self.assertIn("\x1b[?25l", raw)
        self.assertIn("\x1b[?25h", raw)

        clean = ANSI_RE.sub("", raw).replace("\r", "")
        self.assertNotIn("ETA", clean)
        self.assertIn("100.0%", clean)
        # Live per-type completed counts and sizes appear in the dashboard and summary
        self.assertIn("MP4: 1/1 · 1.0 MB", clean)
        self.assertIn("ARW: 6/6 · 1.5 MB", clean)
        idx = clean.rfind("┌─ Copying Files")
        self.assertGreaterEqual(idx, 0)
        box_lines = [ln for ln in clean[idx:].splitlines() if ln.startswith(("┌", "│", "└"))]
        self.assertEqual(len({len(ln) for ln in box_lines}), 1)
        # --scroll-lines 3 -> exactly 3 interior │ rows
        interior_rows = [ln for ln in box_lines if ln.startswith("│")]
        self.assertEqual(len(interior_rows), 3)


class TestScaleAndMoveAndEdgeCases(ImportMediaTestBase):
    def test_large_flat_folder_sidecar_index_and_filename_short_circuit(self) -> None:
        """Verify O(N) DirectorySidecarIndex pairs hundreds of photos/videos accurately and quickly."""
        src = self.tmp_path / "big_card"
        src.mkdir()

        for i in range(1, 101):
            (src / f"2026-10-23_DSC{i:04d}.ARW").write_bytes(b"arw")
            (src / f"2026-10-23_DSC{i:04d}.JPG").write_bytes(b"jpg")
            (src / f"2026-10-23_DSC{i:04d}.XMP").write_text("<xmp/>", encoding="utf-8")
        for i in range(1, 21):
            (src / f"2026-10-23_C{i:04d}.MP4").write_bytes(b"mp4")
            (src / f"2026-10-23_C{i:04d}M01.XML").write_text("<meta/>", encoding="utf-8")

        res = self.run_import("--date-priority", "filename", str(src))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("copied 340", res.stdout)

        arw_dir = self.proj / "01_source_files/02_photo/10/23/ARW"
        jpg_dir = self.proj / "01_source_files/02_photo/10/23/JPG"
        vid_dir = self.proj / "01_source_files/00_video/10/23"
        self.assertEqual(len(list(arw_dir.glob("*.ARW"))), 100)
        self.assertEqual(len(list(arw_dir.glob("*.XMP"))), 100)
        self.assertEqual(len(list(jpg_dir.glob("*.JPG"))), 100)
        self.assertEqual(len(list(vid_dir.glob("*.MP4"))), 20)
        self.assertEqual(len(list(vid_dir.glob("*M01.XML"))), 20)

    def test_move_and_empty_folder_format(self) -> None:
        src = self.tmp_path / "move_src"
        src.mkdir()
        clip = src / "2026-10-23_clip.mp4"
        clip.write_bytes(b"move me")

        flat_cfg = self.proj / "flat.toml"
        flat_cfg.write_text('[types.video]\nfolder_format = ""\n', encoding="utf-8")

        res = self.run_import("--move", "-c", str(flat_cfg), str(src))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(clip.exists())
        self.assertEqual((self.proj / "01_source_files/00_video/2026-10-23_clip.mp4").read_bytes(), b"move me")

    def test_readonly_and_locked_files_and_utime_permission_error(self) -> None:
        """Read-only/uchg source files, locked .part files, and EPERM on utime/chmod must not fail transfers."""
        src = self.tmp_path / "nas_copy"
        src.mkdir()

        locked_src = src / "2026-10-23_locked.mp4"
        locked_src.write_bytes(b"locked nas video")
        orig_mtime = datetime(2026, 10, 23, 12, 0, 0).timestamp()
        os.utime(locked_src, (orig_mtime, orig_mtime))
        os.chmod(locked_src, 0o444)

        resumed_src = src / "2026-10-23_stuck_part.mp4"
        resumed_data = b"already 100 percent copied into part"
        resumed_src.write_bytes(resumed_data)

        dest_dir = self.proj / "01_source_files" / "00_video" / "10" / "23"
        dest_dir.mkdir(parents=True)
        stuck_part = dest_dir / ".2026-10-23_stuck_part.mp4.part"
        stuck_part.write_bytes(resumed_data)
        os.chmod(stuck_part, 0o444)

        chflags = getattr(os, "chflags", None)
        uf_immutable = int(getattr(stat, "UF_IMMUTABLE", 0))
        locked_with_chflags = False
        if callable(chflags) and uf_immutable:
            try:
                chflags(locked_src, uf_immutable)
                chflags(stuck_part, uf_immutable)
                locked_with_chflags = True
            except OSError:
                locked_with_chflags = False

        try:
            res = self.run_import(str(src))
            self.assertEqual(res.returncode, 0, res.stderr)

            dst_locked = dest_dir / "2026-10-23_locked.mp4"
            dst_resumed = dest_dir / "2026-10-23_stuck_part.mp4"
            self.assertEqual(dst_locked.read_bytes(), b"locked nas video")
            self.assertEqual(dst_resumed.read_bytes(), resumed_data)
            self.assertFalse(stuck_part.exists())

            # Destination preserves mtime, is user-writable, and is NOT locked with UF_IMMUTABLE
            dst_stat = dst_locked.stat()
            self.assertAlmostEqual(dst_stat.st_mtime, orig_mtime, delta=2.0)
            self.assertTrue(bool(dst_stat.st_mode & stat.S_IWUSR))
            if locked_with_chflags:
                self.assertEqual(int(getattr(dst_stat, "st_flags", 0)) & uf_immutable, 0)
        finally:
            if locked_with_chflags and callable(chflags):
                for p in (locked_src, stuck_part):
                    if p.exists():
                        chflags(p, 0)
            for p in (locked_src, stuck_part):
                if p.exists():
                    os.chmod(p, 0o644)

        # Simulate external/exFAT/SMB volume raising PermissionError on os.utime and os.chmod
        spec = importlib.util.spec_from_file_location("import_media_mod", TEMPLATE_DIR / "import_media.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
            eperm_src = src / "2026-10-23_eperm.mp4"
            eperm_src.write_bytes(b"exfat eperm video")
            eperm_dst = dest_dir / "2026-10-23_eperm.mp4"
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(mod.os, "utime", side_effect=PermissionError(1, "Operation not permitted"))
                )
                stack.enter_context(
                    mock.patch.object(mod.os, "chmod", side_effect=PermissionError(1, "Operation not permitted"))
                )
                mod.copy_file_with_progress(eperm_src, eperm_dst, lambda _n: None)
            self.assertEqual(eperm_dst.read_bytes(), b"exfat eperm video")
        finally:
            sys.modules.pop(spec.name, None)


class TestDescriptiveErrors(ImportMediaTestBase):
    def test_config_and_cli_validation_errors(self) -> None:
        src = self.tmp_path / "src"
        src.mkdir()

        # Missing explicit config file
        r_missing_cfg = self.run_import("-c", str(self.tmp_path / "nope.toml"), str(src))
        self.assertEqual(r_missing_cfg.returncode, 1)
        self.assertIn("Error while loading config file:", r_missing_cfg.stderr)
        self.assertIn("Config file does not exist", r_missing_cfg.stderr)
        self.assertIn("--init-config", r_missing_cfg.stderr)

        # Invalid TOML syntax
        bad_syntax = self.proj / "bad_syntax.toml"
        bad_syntax.write_text("[general\nverbose = true\n", encoding="utf-8")
        r_syntax = self.run_import("-c", str(bad_syntax), str(src))
        self.assertEqual(r_syntax.returncode, 1)
        self.assertIn("Error while parsing TOML config file:", r_syntax.stderr)
        self.assertIn(str(bad_syntax), r_syntax.stderr)

        # Quoted boolean rejected instead of silently treated as True
        bad_bool = self.proj / "bad_bool.toml"
        bad_bool.write_text('[general]\nverbose = "false"\n', encoding="utf-8")
        r_bool = self.run_import("-c", str(bad_bool), str(src))
        self.assertEqual(r_bool.returncode, 1)
        self.assertIn("general.verbose", r_bool.stderr)
        self.assertIn("TOML boolean", r_bool.stderr)

        # String extensions rejected instead of iterating characters
        bad_ext = self.proj / "bad_ext.toml"
        bad_ext.write_text('[types.video]\nextensions = ".mp4"\n', encoding="utf-8")
        r_ext = self.run_import("-c", str(bad_ext), str(src))
        self.assertEqual(r_ext.returncode, 1)
        self.assertIn("types.video.extensions", r_ext.stderr)
        self.assertIn("TOML array of strings", r_ext.stderr)

        # Passing a single file instead of a folder
        single_file = src / "2026-10-23_clip.mp4"
        single_file.write_bytes(b"mp4")
        r_file = self.run_import(str(single_file))
        self.assertEqual(r_file.returncode, 1)
        self.assertIn("Source path is a file, not a folder", r_file.stderr)
        self.assertIn(str(src), r_file.stderr)

        # Missing --project directory
        r_proj = self.run_import("-p", str(self.tmp_path / "no_such_project"), str(src))
        self.assertEqual(r_proj.returncode, 1)
        self.assertIn("Project directory does not exist", r_proj.stderr)

    def test_transfer_permission_error_and_unreadable_subfolder_warning(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("Permission checks behave differently when running as root")

        src = self.tmp_path / "nas"
        blocked_sub = src / "restricted_sub"
        blocked_sub.mkdir(parents=True)
        (blocked_sub / "2026-10-23_hidden.mp4").write_bytes(b"secret")
        readable_clip = src / "2026-10-23_ok.mp4"
        readable_clip.write_bytes(b"ok video")

        os.chmod(blocked_sub, 0o000)
        try:
            r_warn = self.run_import(str(src))
            self.assertEqual(r_warn.returncode, 0, r_warn.stderr)
            self.assertIn("Warning:", r_warn.stderr)
            self.assertIn("Skipped unreadable folder", r_warn.stderr)
            self.assertIn("restricted_sub", r_warn.stderr)
            self.assertTrue((self.proj / "01_source_files/00_video/10/23/2026-10-23_ok.mp4").is_file())
        finally:
            os.chmod(blocked_sub, 0o755)

        # Unreadable source file produces a clean structured error (no raw Python traceback)
        src2 = self.tmp_path / "nas2"
        src2.mkdir()
        unreadable_clip = src2 / "2026-10-23_unreadable.mp4"
        unreadable_clip.write_bytes(b"cannot read")
        os.chmod(unreadable_clip, 0o000)
        try:
            r_err = self.run_import(str(src2))
            self.assertEqual(r_err.returncode, 1)
            self.assertNotIn("Traceback", r_err.stderr)
            self.assertIn("Error while opening source file for reading:", r_err.stderr)
            self.assertIn(str(unreadable_clip), r_err.stderr)
            self.assertIn("PermissionError", r_err.stderr)
            self.assertIn("Hint:", r_err.stderr)
        finally:
            os.chmod(unreadable_clip, 0o644)


class TestManifestAndVerification(ImportMediaTestBase):
    def test_manifest_inline_blake2b_fast_restart_and_invalidation(self) -> None:
        src = self.tmp_path / "shoot"
        src.mkdir()

        clip_data = os.urandom(512 * 1024)
        photo_data = make_jpeg_with_exif("2026:10:23 14:32:10")
        clip = src / "2026-10-23_clip.mp4"
        photo = src / "DSC00001.JPG"
        sidecar = src / "DSC00001.XMP"
        clip.write_bytes(clip_data)
        photo.write_bytes(photo_data)
        sidecar.write_text("<xmp/>", encoding="utf-8")

        # Seed a partial .part for clip to verify resumed copies still compute full-file BLAKE2b
        vid_dir = self.proj / "01_source_files/00_video/10/23"
        vid_dir.mkdir(parents=True)
        (vid_dir / ".2026-10-23_clip.mp4.part").write_bytes(clip_data[: 200_000])

        r1 = self.run_import(str(src))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("resumed 1", r1.stdout)

        manifest_path = self.proj / ".import_media_manifest.json"
        self.assertTrue(manifest_path.is_file())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        entries = data["entries"]
        self.assertEqual(len(entries), 3)
        self.assertEqual(
            entries["01_source_files/00_video/10/23/2026-10-23_clip.mp4"]["blake2b"],
            hashlib.blake2b(clip_data).hexdigest(),
        )
        self.assertEqual(
            entries["01_source_files/02_photo/10/23/JPG/DSC00001.JPG"]["blake2b"],
            hashlib.blake2b(photo_data).hexdigest(),
        )

        # Restart hits manifest cache cleanly (verbose shows "(verified in manifest)")
        r2 = self.run_import("-v", str(src))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("copied 0", r2.stdout)
        self.assertIn("skipped 3", r2.stdout)
        self.assertIn("(verified in manifest)", r2.stdout)

        # Deleting a destination file invalidates its manifest cache hit and re-copies it
        dst_photo = self.proj / "01_source_files/02_photo/10/23/JPG/DSC00001.JPG"
        dst_photo.unlink()
        r3 = self.run_import(str(src))
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("copied 1", r3.stdout)
        self.assertIn("skipped 2", r3.stdout)
        self.assertEqual(dst_photo.read_bytes(), photo_data)

        # Changing folder_format invalidates cached routing and copies to the new folder
        custom_cfg = self.proj / "reformat.toml"
        custom_cfg.write_text('[types.video]\nfolder_format = "{date}"\n', encoding="utf-8")
        r4 = self.run_import("-c", str(custom_cfg), "--videos-only", str(src))
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertIn("copied 1", r4.stdout)
        self.assertTrue((self.proj / "01_source_files/00_video/2026-10-23/2026-10-23_clip.mp4").is_file())

    def test_verify_and_verify_full_modes_and_issue_detection(self) -> None:
        src = self.tmp_path / "card"
        src.mkdir()
        clip_data = os.urandom(300_000)
        photo_data = os.urandom(120_000)
        (src / "2026-10-23_a.mp4").write_bytes(clip_data)
        (src / "2026-10-23_b.arw").write_bytes(photo_data)

        # Mutual exclusion guard
        r_bad = self.run_import("--verify", "--dry-run", str(src))
        self.assertEqual(r_bad.returncode, 2)

        # Transfer first
        r_copy = self.run_import(str(src))
        self.assertEqual(r_copy.returncode, 0, r_copy.stderr)

        # Fast --verify with source passes
        r_vfast = self.run_import("--verify", "-v", str(src))
        self.assertEqual(r_vfast.returncode, 0, r_vfast.stderr)
        self.assertIn("Verified OK", r_vfast.stdout)
        self.assertIn("2/2 files", r_vfast.stdout)

        # Full --verify-full with source passes via manifest BLAKE2b
        r_vfull = self.run_import("--verify-full", "-v", str(src))
        self.assertEqual(r_vfull.returncode, 0, r_vfull.stderr)
        self.assertIn("Verified OK", r_vfull.stdout)
        self.assertIn("blake2b", r_vfull.stdout)
        self.assertIn("(blake2b via manifest)", r_vfull.stdout)

        # Corrupt 1 bit in the middle of the destination video (keeping identical file size!)
        dst_clip = self.proj / "01_source_files/00_video/10/23/2026-10-23_a.mp4"
        corrupted = bytearray(clip_data)
        corrupted[len(corrupted) // 2] ^= 0x01
        dst_clip.write_bytes(bytes(corrupted))

        # Fast --verify still passes on size, while --verify-full catches the 1-bit corruption!
        r_vfull_bad = self.run_import("--verify-full", str(src))
        self.assertEqual(r_vfull_bad.returncode, 1)
        self.assertIn("Verification FAILED", r_vfull_bad.stdout)
        self.assertIn("1 corrupt", r_vfull_bad.stdout)
        self.assertIn("CORRUPT", r_vfull_bad.stdout)
        self.assertIn("blake2b mismatch", r_vfull_bad.stdout)

        # Remove source folder completely and run manifest-only --verify-full (no sources arg)
        shutil.rmtree(src)
        r_manifest_only_bad = self.run_import("--verify-full")
        self.assertEqual(r_manifest_only_bad.returncode, 1)
        self.assertIn("CORRUPT", r_manifest_only_bad.stdout)

        # Restore clip and replace photo with a partial .part -> manifest-only --verify catches PARTIAL
        dst_clip.write_bytes(clip_data)
        dst_photo = self.proj / "01_source_files/02_photo/10/23/ARW/2026-10-23_b.arw"
        dst_photo.unlink()
        (dst_photo.parent / ".2026-10-23_b.arw.part").write_bytes(photo_data[: 50_000])
        r_partial = self.run_import("--verify")
        self.assertEqual(r_partial.returncode, 1)
        self.assertIn("1 partial", r_partial.stdout)
        self.assertIn("PARTIAL", r_partial.stdout)

        # Remove .part -> manifest-only --verify catches MISSING
        (dst_photo.parent / ".2026-10-23_b.arw.part").unlink()
        r_missing = self.run_import("--verify")
        self.assertEqual(r_missing.returncode, 1)
        self.assertIn("1 missing", r_missing.stdout)
        self.assertIn("MISSING", r_missing.stdout)

        # Restore photo -> manifest-only --verify-full passes cleanly!
        dst_photo.write_bytes(photo_data)
        r_ok = self.run_import("--verify-full")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertIn("Verified OK", r_ok.stdout)

    def test_toml_post_verify_option(self) -> None:
        src = self.tmp_path / "src"
        src.mkdir()
        (src / "2026-10-23_clip.mp4").write_bytes(os.urandom(64 * 1024))
        (src / "2026-10-23_pic.jpg").write_bytes(os.urandom(32 * 1024))

        # Invalid post_verify value rejected cleanly
        bad_cfg = self.proj / "bad_pv.toml"
        bad_cfg.write_text('[general]\npost_verify = "bogus"\n', encoding="utf-8")
        r_bad = self.run_import("-c", str(bad_cfg), str(src))
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("general.post_verify", r_bad.stderr)

        # post_verify = "fast" runs automatically after transfer
        fast_cfg = self.proj / "fast_pv.toml"
        fast_cfg.write_text('[general]\npost_verify = "fast"\n', encoding="utf-8")
        r_fast = self.run_import("-c", str(fast_cfg), str(src))
        self.assertEqual(r_fast.returncode, 0, r_fast.stderr)
        self.assertIn("Post-transfer verification [VERIFY]", r_fast.stdout)
        self.assertIn("Verified OK", r_fast.stdout)
        self.assertIn("fast", r_fast.stdout)

        # post_verify = "full" runs full BLAKE2b verification automatically after transfer
        full_cfg = self.proj / "full_pv.toml"
        full_cfg.write_text('[general]\npost_verify = "full"\n', encoding="utf-8")
        r_full = self.run_import("-c", str(full_cfg), "--force", str(src))
        self.assertEqual(r_full.returncode, 0, r_full.stderr)
        self.assertIn("Post-transfer verification [VERIFY FULL]", r_full.stdout)
        self.assertIn("Verified OK", r_full.stdout)
        self.assertIn("blake2b", r_full.stdout)

    def test_reused_sd_card_mount_path_preserves_all_manifest_entries(self) -> None:
        """Two cards mounted at the same path (e.g. /Volumes/Untitled) keep separate manifest entries."""
        card_mount = self.tmp_path / "Untitled" / "DCIM"
        card_mount.mkdir(parents=True)
        card_file = card_mount / "2026-10-23_DSC00001.ARW"

        # Card 1 import
        card1_data = os.urandom(80_000)
        card_file.write_bytes(card1_data)
        t1 = datetime(2026, 10, 23, 10, 0, 0).timestamp()
        os.utime(card_file, (t1, t1))
        r1 = self.run_import(str(self.tmp_path / "Untitled"))
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Swap in Card 2 at the exact same path with different bytes and timestamp
        card2_data = os.urandom(90_000)
        card_file.write_bytes(card2_data)
        t2 = datetime(2026, 10, 23, 14, 0, 0).timestamp()
        os.utime(card_file, (t2, t2))
        r2 = self.run_import(str(self.tmp_path / "Untitled"))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("renamed 1", r2.stdout)

        # Both destination files exist AND both remain tracked in the manifest
        manifest_data = json.loads((self.proj / ".import_media_manifest.json").read_text(encoding="utf-8"))
        entries = manifest_data["entries"]
        self.assertIn("01_source_files/02_photo/10/23/ARW/2026-10-23_DSC00001.ARW", entries)
        self.assertIn("01_source_files/02_photo/10/23/ARW/2026-10-23_DSC00001_1.ARW", entries)
        self.assertEqual(
            entries["01_source_files/02_photo/10/23/ARW/2026-10-23_DSC00001.ARW"]["blake2b"],
            hashlib.blake2b(card1_data).hexdigest(),
        )
        self.assertEqual(
            entries["01_source_files/02_photo/10/23/ARW/2026-10-23_DSC00001_1.ARW"]["blake2b"],
            hashlib.blake2b(card2_data).hexdigest(),
        )

        # Manifest-only --verify-full checks BOTH Card 1 and Card 2 files
        r_ver = self.run_import("--verify-full")
        self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
        self.assertIn("2/2 files", r_ver.stdout)

        # Corrupt Card 1's file -> manifest-only --verify-full still detects it!
        dst1 = self.proj / "01_source_files/02_photo/10/23/ARW/2026-10-23_DSC00001.ARW"
        bad1 = bytearray(card1_data)
        bad1[0] ^= 0xFF
        dst1.write_bytes(bytes(bad1))
        r_bad = self.run_import("--verify-full")
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("CORRUPT", r_bad.stdout)

    def test_remove_orphans_flag(self) -> None:
        # Rejects invalid combinations
        r_with_src = self.run_import("--remove-orphans", str(self.tmp_path))
        self.assertEqual(r_with_src.returncode, 2)
        r_with_force = self.run_import("--remove-orphans", "--force")
        self.assertEqual(r_with_force.returncode, 2)

        # Clean project reports none found
        r_empty = self.run_import("--remove-orphans")
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        self.assertIn("No orphaned .part files found.", r_empty.stdout)

        # Create video + photo orphaned .part files (one alongside final file, one locked/read-only)
        vid_dir = self.proj / "01_source_files/00_video/10/23"
        pho_dir = self.proj / "01_source_files/02_photo/10/23/ARW"
        vid_dir.mkdir(parents=True)
        pho_dir.mkdir(parents=True)

        vid_final = vid_dir / "C0001.MP4"
        vid_final.write_bytes(b"complete video")
        vid_part = vid_dir / ".C0001.MP4.part"
        vid_part.write_bytes(b"stale part")

        pho_part = pho_dir / ".DSC00001.ARW.part"
        pho_part.write_bytes(b"incomplete raw bytes")
        os.chmod(pho_part, 0o444)

        chflags = getattr(os, "chflags", None)
        uf_immutable = int(getattr(stat, "UF_IMMUTABLE", 0))
        if callable(chflags) and uf_immutable:
            with contextlib.suppress(OSError):
                chflags(pho_part, uf_immutable)

        try:
            # --dry-run previews without deleting
            r_dry = self.run_import("--remove-orphans", "--dry-run")
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            self.assertIn("Would remove 2 orphaned .part files", r_dry.stdout)
            self.assertIn("(final file exists)", r_dry.stdout)
            self.assertIn("(incomplete transfer)", r_dry.stdout)
            self.assertTrue(vid_part.is_file())
            self.assertTrue(pho_part.is_file())

            # --videos-only removes only the video .part file
            r_vids = self.run_import("--remove-orphans", "--videos-only")
            self.assertEqual(r_vids.returncode, 0, r_vids.stderr)
            self.assertIn("Cleaned up 1 orphaned .part file", r_vids.stdout)
            self.assertFalse(vid_part.exists())
            self.assertTrue(vid_final.is_file())
            self.assertTrue(pho_part.is_file())

            # Full --remove-orphans unlocks and removes the locked photo .part file too
            r_all = self.run_import("--remove-orphans")
            self.assertEqual(r_all.returncode, 0, r_all.stderr)
            self.assertIn("Cleaned up 1 orphaned .part file", r_all.stdout)
            self.assertFalse(pho_part.exists())
        finally:
            if pho_part.exists():
                if callable(chflags) and uf_immutable:
                    with contextlib.suppress(OSError):
                        chflags(pho_part, 0)
                with contextlib.suppress(OSError):
                    os.chmod(pho_part, 0o644)


if __name__ == "__main__":
    unittest.main()
