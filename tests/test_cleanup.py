import os
import struct
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cleanup_folders import (
    _date_from_filename,
    _format_name,
    apply_plan,
    build_plan,
    read_exif_date,
)


def tiny_tiff_with_datetime(text=b"2022:12:15 10:20:30\x00"):
    """Build a minimal little-endian TIFF with DateTimeOriginal in the Exif IFD."""
    header = b"II" + struct.pack("<H", 42) + struct.pack("<I", 8)
    exif_ifd_offset = 8 + 2 + 12 + 4          # 26
    value_offset = exif_ifd_offset + 2 + 12 + 4  # 44
    ifd0 = (struct.pack("<H", 1)
            + struct.pack("<HHI", 0x8769, 4, 1) + struct.pack("<I", exif_ifd_offset)
            + struct.pack("<I", 0))
    exif = (struct.pack("<H", 1)
            + struct.pack("<HHI", 0x9003, 2, len(text)) + struct.pack("<I", value_offset)
            + struct.pack("<I", 0))
    blob = header + ifd0 + exif
    return blob + text


class ExifReaderTest(unittest.TestCase):
    def test_reads_datetimeoriginal_from_tiff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "photo.tif")
            with open(path, "wb") as f:
                f.write(tiny_tiff_with_datetime())
            self.assertEqual(read_exif_date(path), date(2022, 12, 15))

    def test_reads_datetimeoriginal_from_jpeg_app1(self):
        tiff = tiny_tiff_with_datetime()
        app1_payload = b"Exif\x00\x00" + tiff
        jpeg = (b"\xff\xd8"
                + b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload
                + b"\xff\xd9")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "photo.jpg")
            with open(path, "wb") as f:
                f.write(jpeg)
            self.assertEqual(read_exif_date(path), date(2022, 12, 15))

    def test_missing_or_garbage_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "photo.jpg")
            with open(path, "wb") as f:
                f.write(b"not a photo")
            self.assertIsNone(read_exif_date(path))
            self.assertIsNone(read_exif_date(os.path.join(tmp, "missing.jpg")))


class HelpersTest(unittest.TestCase):
    def test_filename_date_fallback(self):
        self.assertEqual(_date_from_filename("PXL_20220625_060528038.jpg"), date(2022, 6, 25))
        self.assertEqual(_date_from_filename("20190731_202558.jpg"), date(2019, 7, 31))
        self.assertIsNone(_date_from_filename("NIK_0848.JPG"))

    def test_format_name(self):
        self.assertEqual(_format_name(date(2022, 12, 15), date(2022, 12, 18), "AB46 Labis"),
                         "2022_12_15-18 AB46 Labis")
        self.assertEqual(_format_name(date(2023, 4, 10), date(2023, 4, 10), "Bangkok"),
                         "2023_04_10 Bangkok")


class PlanTest(unittest.TestCase):
    def test_plan_builds_simple_rename_without_touching_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "2020/2020_01/2020-01-18 Data Science Summit"
            src.mkdir(parents=True)
            actions = build_plan(root, root, {"nef"}, {"jpg"}, 4, 2, log=lambda _m: None)
            renames = [a for a in actions if a["kind"] == "rename"]
            self.assertEqual(len(renames), 1)
            self.assertEqual(renames[0]["src"], src)
            self.assertEqual(renames[0]["dest"].name, "2020_01_18 Data Science Summit")
            self.assertTrue(src.is_dir())  # planning never modifies

    def test_apply_plan_renames_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "old"
            src.mkdir()
            action = {"kind": "rename", "src": src, "dest": root / "new", "reason": "test"}
            self.assertEqual(apply_plan([action], log=lambda _m: None), 0)
            self.assertTrue((root / "new").is_dir())
            self.assertFalse(src.exists())


if __name__ == "__main__":
    unittest.main()
