import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sync_engine import (
    is_ignored_folder,
    is_shoot_folder,
    parse_date_from_name,
    resolve_shoot_folders,
    scan_root_folder,
)


def write(path, content=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


class NamingTest(unittest.TestCase):
    def test_single_day_parse(self):
        self.assertEqual(
            parse_date_from_name("2026_07_01 ISO test"),
            (date(2026, 7, 1), "ISO test"),
        )

    def test_multi_day_parse_uses_start_date_and_clean_title(self):
        self.assertEqual(
            parse_date_from_name("2024_11_29-01 AFA Suntec"),
            (date(2024, 11, 29), "AFA Suntec"),
        )

    def test_shoot_folder_boundary(self):
        self.assertTrue(is_shoot_folder("2026_07_01 ISO test"))
        self.assertTrue(is_shoot_folder("2024_11_29-01 AFA Suntec"))
        self.assertFalse(is_shoot_folder("2022_12 AB46 copy for upload"))
        self.assertFalse(is_shoot_folder("2023_04 Bangkok"))
        self.assertFalse(is_shoot_folder("2020-01-18 Data Science Summit"))
        self.assertFalse(is_shoot_folder("2024_11_29-01AFA Suntec"))

    def test_ignored_folder_names_case_insensitive(self):
        for name in ("_logs", "MOVIE", "Video", "RAW VIDS", "sjcam"):
            self.assertTrue(is_ignored_folder(name))
        self.assertFalse(is_ignored_folder("2026_07_01 Video shoot"))


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return scan_root_folder(
            self.root, ["nef"], ["jpg", "jpeg"], 90,
            log=self.logs.append, max_depth=6,
        )

    def test_multi_day_shoot_stops_recursion_and_aggregates_nested_counts(self):
        shoot = os.path.join(self.root, "2024", "2024_11", "2024_11_29-01 AFA Suntec")
        write(os.path.join(shoot, "Day 1", "dslr", "a.NEF"))
        write(os.path.join(shoot, "Day 1", "dslr", "a.JPG"))
        write(os.path.join(shoot, "Day 2", "dslr", "b.NEF"))
        write(os.path.join(shoot, "Day 2", "GoPro", "PHOTO", "c.JPG"))
        write(os.path.join(shoot, "Exports", "Key Shots", "d.JPG"))

        records = self.scan()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["name"], "2024_11_29-01 AFA Suntec")
        self.assertEqual(rec["date"], date(2024, 11, 29))
        self.assertEqual(rec["raw_count"], 2)
        self.assertEqual(rec["processed_count"], 3)

    def test_shoot_folder_not_descended_into_even_if_subfolder_looks_dated(self):
        shoot = os.path.join(self.root, "2026_07", "2026_07_01 Top Shoot")
        write(os.path.join(shoot, "2026_07_02 Inner", "a.JPG"))
        records = self.scan()
        self.assertEqual([r["name"] for r in records], ["2026_07_01 Top Shoot"])
        self.assertEqual(records[0]["processed_count"], 1)

    def test_zero_photo_folders_are_ignored(self):
        write(os.path.join(self.root, "2026", "2026_11", "2026_11_27 AFA D3", "clip.mp4"))
        write(os.path.join(self.root, "2026", "2026_11", "2026_11_28 Notes", "readme.txt"))
        write(os.path.join(self.root, "2026", "2026_11", "Empty Undated", "readme.txt"))
        self.assertEqual(self.scan(), [])

    def test_utility_folders_are_ignored_even_if_they_contain_photos(self):
        write(os.path.join(self.root, "_logs", "2026_01_01 fake", "a.NEF"))
        write(os.path.join(self.root, "2026", "_logs", "a.JPG"))
        write(os.path.join(self.root, "2026", "MOVIE", "a.JPG"))
        write(os.path.join(self.root, "2026", "RAW VIDS", "a.JPG"))
        write(os.path.join(self.root, "2026", "2026_08", "Video", "a.JPG"))
        self.assertEqual(self.scan(), [])

    def test_real_shoot_still_indexed_alongside_ignored_and_empty_folders(self):
        write(os.path.join(self.root, "2026", "_logs", "log.txt"))
        write(os.path.join(self.root, "2026", "2026_08", "2026_08_01 Good Shoot", "RAW", "a.NEF"))
        write(os.path.join(self.root, "2026", "2026_08", "2026_08_01 Good Shoot", "PX01", "a.jpg"))
        write(os.path.join(self.root, "2026", "2026_08", "2026_08_02 Empty", "note.txt"))
        records = self.scan()
        self.assertEqual([r["name"] for r in records], ["2026_08_01 Good Shoot"])
        self.assertEqual((records[0]["raw_count"], records[0]["processed_count"]), (1, 1))

    def test_utility_subfolder_inside_shoot_not_counted(self):
        shoot = os.path.join(self.root, "2026_09", "2026_09_03 Dr Clean Office")
        write(os.path.join(shoot, "RAW PICS", "a.ARW"))
        write(os.path.join(shoot, "Exports", "Key Shots", "a.jpg"))
        write(os.path.join(shoot, "Video", "clip.jpg"))
        write(os.path.join(shoot, "RAW VIDS", "raw.jpg"))
        records = scan_root_folder(self.root, ["arw"], ["jpg"], 90, log=lambda _m: None)
        self.assertEqual([r["name"] for r in records], ["2026_09_03 Dr Clean Office"])
        self.assertEqual((records[0]["raw_count"], records[0]["processed_count"]), (1, 1))

    def test_resolve_ignores_utility_folder(self):
        util = os.path.join(self.root, "_logs")
        write(os.path.join(util, "x.log"))
        self.assertEqual(resolve_shoot_folders(util), [])


if __name__ == "__main__":
    unittest.main()
