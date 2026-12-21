"""
cleanup_folders.py
One-off folder cleanup for PhotoVault: brings the few folders that don't follow
the `YYYY_MM_DD <Event/Client> <Location>` (or `YYYY_MM_DD-DD <Trip>`) naming
convention back in line, so the scanner can index each shoot as a single row.

What it does:
  1. Multi-day trips: reads EXIF DateTimeOriginal from a sample of photos under
     the parent trip folder and renames it to `YYYY_MM_DD-DD <Trip Name> <Location>`.
  2. Hyphenated dates: renames `YYYY-MM-DD ...` to `YYYY_MM_DD ...` (with a
     couple of display-name fixes).
  3. Missing date prefixes: reads EXIF dates for RVRC FOC (Day 2-4, combined
     into one trip folder) and Tioman group photos, and renames them with a
     date prefix.
  4. Lists empty/utility folders it finds for safe manual deletion or exclusion
     (never deletes anything itself).

Usage:
    python cleanup_folders.py --dry-run     # preview only, changes nothing
    python cleanup_folders.py               # apply the planned renames

Note on EXIF sampling: PhotoVault drives can have very high per-file open
latency, so reading every file can take hours. By default the script reads
EXIF from an evenly spaced sample of photos per directory (first/last/etc.)
across the whole folder tree, in parallel, which is enough to establish the
earliest and latest shoot dates. Use --files-per-dir to adjust.

Standard library only (no new dependencies).
"""

import argparse
import os
import re
import struct
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

from config_manager import load_config

DEFAULT_S_ROOT = Path("S:/")
DEFAULT_J_ROOT = Path(r"J:\#PhotoVault_TRANS_HDD")

# Folder names that are infrastructure/utility, never shoots.
UTILITY_FOLDER_NAMES = {"_logs", "movie", "video", "raw vids", "sjcam"}

SHOOT_NAME_RE = re.compile(r"^\d{4}_\d{2}_\d{2}(?:-\d{2})?\s+")

# Multi-day trips: relative path under S:/, display name, and any subfolders to
# ignore when reading EXIF dates (e.g. scratch/duplicate-check folders holding
# photos from an older trip that would skew the date range).
MULTI_DAY_TRIPS = [
    {
        "path": "2022/2022_12/2022_12 AB46 copy for upload",
        "label": "AB46 Labis",
        "exclude": ["from gdrive check if dupe"],
    },
    {"path": "2023/2023_04/2023_04 Bangkok", "label": "Bangkok"},
    {"path": "2024/2024_11/2024_11 Tokyo Japan", "label": "Tokyo Japan"},
]

# (root key, relative path, new folder name)
SIMPLE_RENAMES = [
    ("S", "2020/2020_01/2020-01-18 Data Science Summit", "2020_01_18 Data Science Summit"),
    ("S", "2022/2022_11/2022-11-26 AFA D2", "2022_11_26 AFA Day 2 Suntec"),
    ("J", "2026/2026_09/2026-09-03 Dr Clean Office", "2026_09_03 Dr Clean Office"),
]

# RVRC FOC 2019 Day 2-4: three sibling folders that together are one multi-day trip.
RVRC_DAY_PATHS = [
    "2019/2019_07/RVRC FOC 2019 Day 2",
    "2019/2019_07/RVRC FOC 2019 Day 3",
    "2019/2019_07/RVRC FOC 2019 Day 4",
]
RVRC_LABEL = "RVRC FOC Day 2\u20134"

# Tioman group photos: rename the parent folder; its nested "Group photos for tele"
# subfolder is then aggregated by the scanner as part of the same shoot.
TIOMAN_PATH = "2022/2022_06/2022_06 Tioman group photos"
TIOMAN_LABEL = "Tioman Group Photos"

# Empty/utility folders to report for safe deletion or exclusion.
EMPTY_CANDIDATES = [
    ("J", "_logs"),
    ("J", "2026/_logs"),
    ("S", "2022/2022_11/2022-11-27 AFA D3"),
    ("S", "2022/2022_12/2022_12 AB46 copy for upload/AB46 Day 4/Gopro/MOVIE"),
    ("S", "2022/2022_12/2022_12 AB46 copy for upload/AB46 Night 1/Gopro/MOVIE"),
    ("S", "2022/2022_12/2022_12 AB46 copy for upload/AB46 Night 2/GoPro/MOVIE"),
    ("S", "2022/2022_12/2022_12 AB46 copy for upload/AB46 Night 3/GoPro/For Ivy THANKS"),
    ("S", "2022/2022_12/2022_12 AB46 copy for upload/Steph Irvin's Bizzare Adventures/Raw"),
    ("S", "2023/2023_04/2023_04 Bangkok/GoPro/MOVIE"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 1/sjcam"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 2/sjcam"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 3/sjcam"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 4/sjcam"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 5/sjcam"),
    ("S", "2024/2024_11/2024_11 Tokyo Japan/Day 6/sjcam"),
    ("J", "2026/2026_09/2026-09-03 Dr Clean Office/RAW VIDS"),
    ("J", "2026/2026_09/2026-09-03 Dr Clean Office/Video"),
    ("J", "2026/2026_09/2026-09-03 Dr Clean Office/Exports/Video"),
]

EXIF_PHOTO_EXTS = {
    "jpg", "jpeg", "nef", "cr2", "cr3", "arw", "dng", "raf", "orf", "rw2",
    "tif", "tiff",
}

FILENAME_DATE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?!\d)"
    r"|(?<!\d)((?:19|20)\d{2})[-_.](\d{2})[-_.](\d{2})(?!\d)"
)


# ---------------------------------------------------------------------------
# EXIF DateTimeOriginal reader (JPEG + TIFF-based RAW; pure stdlib)
# ---------------------------------------------------------------------------

def _parse_tiff_datetime(tiff: bytes):
    if len(tiff) < 8:
        return None
    if tiff[:2] == b"II":
        bo = "<"
    elif tiff[:2] == b"MM":
        bo = ">"
    else:
        return None
    if struct.unpack(bo + "H", tiff[2:4])[0] != 42:
        return None

    def read_ifd(offset: int) -> dict:
        if offset < 0 or offset + 2 > len(tiff):
            return {}
        count = struct.unpack(bo + "H", tiff[offset:offset + 2])[0]
        entries = {}
        for i in range(count):
            pos = offset + 2 + i * 12
            if pos + 12 > len(tiff):
                break
            tag, typ, cnt = struct.unpack(bo + "HHI", tiff[pos:pos + 8])
            entries[tag] = (typ, cnt, tiff[pos + 8:pos + 12])
        return entries

    def as_int(entry):
        typ, _cnt, raw = entry
        if typ == 3:
            return struct.unpack(bo + "H", raw[:2])[0]
        if typ == 4:
            return struct.unpack(bo + "I", raw)[0]
        return None

    def as_str(entry):
        typ, cnt, raw = entry
        if typ == 2 and cnt <= 4:
            data = raw[:cnt]
        else:
            offset = as_int(entry) if typ in (3, 4) else struct.unpack(bo + "I", raw)[0]
            if offset < 0 or offset + cnt > len(tiff):
                return None
            data = tiff[offset:offset + cnt]
        text = data.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
        return text or None

    ifd0_offset = struct.unpack(bo + "I", tiff[4:8])[0]
    ifd0 = read_ifd(ifd0_offset)
    if 0x8769 in ifd0:
        exif_offset = as_int(ifd0[0x8769])
        if exif_offset is not None:
            exif_ifd = read_ifd(exif_offset)
            for tag in (0x9003, 0x9004):  # DateTimeOriginal, DateTimeDigitized
                if tag in exif_ifd:
                    text = as_str(exif_ifd[tag])
                    if text:
                        return _parse_exif_date(text)
    if 0x0132 in ifd0:  # DateTime (fallback)
        text = as_str(ifd0[0x0132])
        if text:
            return _parse_exif_date(text)
    return None


def _parse_exif_date(text: str):
    text = text.strip()
    for fmt, length in (("%Y:%m:%d %H:%M:%S", 19), ("%Y:%m:%d", 10)):
        try:
            d = datetime.strptime(text[:length], fmt).date()
        except ValueError:
            continue
        if 1990 <= d.year <= 2100:
            return d
    return None


def read_exif_date(path: str, max_bytes: int = 128 * 1024):
    """Return the photo's EXIF DateTimeOriginal as a date, or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(max_bytes)
    except OSError:
        return None
    if len(head) < 8:
        return None

    if head[:2] == b"\xff\xd8":  # JPEG
        pos = 2
        tiff = None
        while pos + 4 <= len(head):
            if head[pos] != 0xFF:
                break
            while pos < len(head) and head[pos] == 0xFF:
                pos += 1
            if pos >= len(head):
                break
            marker = head[pos]
            pos += 1
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > len(head):
                break
            seg_len = struct.unpack(">H", head[pos:pos + 2])[0]
            seg_start = pos + 2
            if marker == 0xE1 and head[seg_start:seg_start + 6] == b"Exif\x00\x00":
                tiff = head[seg_start + 6:pos + seg_len]
                break
            if marker == 0xDA:  # start of scan; no EXIF after this
                break
            pos += seg_len
        if tiff is None:
            return None
        return _parse_tiff_datetime(tiff)

    if head[:4] in (b"II*\x00", b"MM\x00*"):  # TIFF-based RAW (NEF, ARW, CR2, DNG...)
        return _parse_tiff_datetime(head)

    return None


# ---------------------------------------------------------------------------
# Folder sampling / date range
# ---------------------------------------------------------------------------

def _extension_set(extensions) -> set:
    return {str(e).lower().lstrip(".") for e in extensions}


def _walk_media(folder: Path, media_exts: set, exclude_dirs=()) -> dict:
    """Walk folder; return {dir_path: [(filename, mtime), ...]} for media files."""
    excluded = {os.path.normcase(os.path.normpath(str(p))) for p in exclude_dirs}
    by_dir = {}
    stack = [str(folder)]
    while stack:
        root = stack.pop()
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        files = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if os.path.normcase(os.path.normpath(entry.path)) not in excluded:
                        stack.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = entry.name
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in media_exts:
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                mtime = None
            files.append((name, mtime))
        if files:
            files.sort(key=lambda item: item[0].lower())
            by_dir[root] = files
    return by_dir


def _evenly_spaced(items: list, count: int) -> list:
    if count <= 0 or not items:
        return []
    if len(items) <= count:
        return list(items)
    if count == 1:
        return [items[0]]
    indices = sorted({round(i * (len(items) - 1) / (count - 1)) for i in range(count)})
    return [items[i] for i in indices]


def _sample_files(by_dir: dict, files_per_dir: int, processed_exts: set) -> list:
    """Pick up to files_per_dir evenly spaced photos per directory, deduping RAW+JPG pairs."""
    samples = []
    for root in sorted(by_dir):
        # Prefer the processed copy when a RAW and JPG share a stem (same EXIF date).
        by_stem = {}
        for name, mtime in by_dir[root]:
            stem, ext = os.path.splitext(name)
            key = stem.lower()
            rank = 0 if ext.lower().lstrip(".") in processed_exts else 1
            prev = by_stem.get(key)
            if prev is None or rank < prev[2]:
                by_stem[key] = (name, mtime, rank)
        unique = sorted(by_stem.values(), key=lambda item: item[0].lower())
        for name, mtime, _rank in _evenly_spaced(unique, files_per_dir):
            samples.append((os.path.join(root, name), name, mtime))
    return samples


def _date_from_filename(name: str):
    match = FILENAME_DATE_RE.search(name)
    if not match:
        return None
    groups = [g for g in match.groups() if g is not None]
    try:
        d = date(int(groups[0]), int(groups[1]), int(groups[2]))
    except (ValueError, IndexError):
        return None
    return d if 1990 <= d.year <= 2100 else None


def _mtime_date(mtime):
    if not mtime:
        return None
    try:
        return datetime.fromtimestamp(mtime).date()
    except (OSError, OverflowError, ValueError):
        return None


def date_range_for_folders(folders: list, raw_exts: set, processed_exts: set,
                           files_per_dir: int = 4, workers: int = 8, log=print,
                           exclude_dirs=()):
    """
    Sample photos under `folders` and return:
      (earliest_date, latest_date, media_file_count, sampled_count, exif_count, method)
    or (None, None, ...) if no date could be determined.
    """
    media_exts = raw_exts | processed_exts | EXIF_PHOTO_EXTS
    by_dir = {}
    for folder in folders:
        if not folder.is_dir():
            continue
        log(f"    Walking {folder} ...")
        found = _walk_media(folder, media_exts, exclude_dirs)
        for root, files in found.items():
            by_dir[root] = files
    total_files = sum(len(v) for v in by_dir.values())
    samples = _sample_files(by_dir, files_per_dir, processed_exts)
    if not samples:
        return None, None, total_files, 0, 0, "none"

    log(f"    Reading EXIF from {len(samples)} sampled photo(s) "
        f"out of {total_files} media file(s) ...")
    def _read(item):
        path, name, mtime = item
        return read_exif_date(path), name, mtime

    exif_dates = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(_read, samples))
    for d, _name, _mtime in results:
        if d:
            exif_dates.append(d)
    if exif_dates:
        return min(exif_dates), max(exif_dates), total_files, len(samples), len(exif_dates), "exif"

    # Fallbacks only if EXIF yielded nothing at all.
    name_dates = []
    for files in by_dir.values():
        for name, _mtime in files:
            d = _date_from_filename(name)
            if d:
                name_dates.append(d)
    if name_dates:
        return min(name_dates), max(name_dates), total_files, len(samples), 0, "filename"

    mtime_dates = [d for d in (_mtime_date(mtime) for _p, _n, mtime in samples) if d]
    if mtime_dates:
        return min(mtime_dates), max(mtime_dates), total_files, len(samples), 0, "file mtime"
    return None, None, total_files, len(samples), 0, "none"


def count_media_files(folder: Path, media_exts: set) -> int:
    count = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in media_exts:
                count += 1
    return count


# ---------------------------------------------------------------------------
# Plan building
# ---------------------------------------------------------------------------

def _root_path(root_key: str, s_root: Path, j_root: Path) -> Path:
    return s_root if root_key == "S" else j_root


def _format_name(start: date, end: date, label: str) -> str:
    if end and end > start:
        return f"{start:%Y_%m_%d}-{end:%d} {label}"
    return f"{start:%Y_%m_%d} {label}"


def build_plan(s_root: Path, j_root: Path, raw_exts: set, processed_exts: set,
               files_per_dir: int, workers: int, log=print) -> list:
    """Return a list of action dicts. Never modifies anything."""
    actions = []

    def add_rename(src: Path, new_name: str, reason: str, details: str = ""):
        dest = src.parent / new_name
        if not SHOOT_NAME_RE.match(new_name):
            log(f"  ! Skipping {src}: generated name {new_name!r} does not match the shoot pattern")
            return
        if dest.exists():
            log(f"  ! Skipping {src}: destination already exists: {dest}")
            return
        actions.append({
            "kind": "rename", "src": src, "dest": dest,
            "reason": reason, "details": details,
        })

    # 1. Multi-day trips
    for trip in MULTI_DAY_TRIPS:
        rel_path, label = trip["path"], trip["label"]
        src = s_root / rel_path
        excludes = [src / rel for rel in trip.get("exclude", [])]
        log(f"  Trip: {src}")
        if not src.is_dir():
            log("    - folder not found (already renamed?) - skipping")
            continue
        for excluded in excludes:
            if excluded.is_dir():
                log(f"    (excluding from EXIF date range: {excluded.name})")
        start, end, total, sampled, exif_count, method = date_range_for_folders(
            [src], raw_exts, processed_exts, files_per_dir, workers, log,
            exclude_dirs=excludes)
        if not start:
            log("    ! Could not determine a date - skipping")
            continue
        new_name = _format_name(start, end, label)
        details = (f"{start.isoformat()}"
                   + (f" .. {end.isoformat()}" if end and end > start else "")
                   + f" ({method} from {exif_count}/{sampled} sampled photos, {total} media files)")
        log(f"    Date range: {details}")
        log(f"    Rename -> {new_name}")
        add_rename(src, new_name, "multi-day trip", details)

    # 2. Simple hyphenated-date / display-name renames
    for root_key, rel_path, new_name in SIMPLE_RENAMES:
        src = _root_path(root_key, s_root, j_root) / rel_path
        log(f"  Rename: {src}")
        if not src.is_dir():
            log("    - folder not found (already renamed?) - skipping")
            continue
        log(f"    -> {new_name}")
        add_rename(src, new_name, "normalise naming")

    # 3a. RVRC FOC Day 2-4: combine into one multi-day trip folder
    rvrc_sources = [s_root / p for p in RVRC_DAY_PATHS]
    existing_rvrc = [p for p in rvrc_sources if p.is_dir()]
    log("  RVRC FOC Day 2-4 (combine into one trip folder):")
    for p in rvrc_sources:
        log(f"    {'found  ' if p.is_dir() else 'missing'} {p}")
    if existing_rvrc:
        start, end, total, sampled, exif_count, method = date_range_for_folders(
            existing_rvrc, raw_exts, processed_exts, files_per_dir, workers, log)
        if not start:
            log("    ! Could not determine a date - skipping")
        else:
            new_name = _format_name(start, end, RVRC_LABEL)
            dest_parent = existing_rvrc[0].parent / new_name
            details = (f"{start.isoformat()}"
                       + (f" .. {end.isoformat()}" if end and end > start else "")
                       + f" ({method} from {exif_count}/{sampled} sampled photos, {total} media files)")
            log(f"    Date range: {details}")
            log(f"    Combine -> {dest_parent}")
            if not SHOOT_NAME_RE.match(new_name):
                log(f"    ! Generated name {new_name!r} does not match the shoot pattern - skipping")
            elif dest_parent.exists():
                log(f"    ! Destination already exists: {dest_parent} - skipping")
            else:
                actions.append({
                    "kind": "combine", "sources": existing_rvrc, "dest": dest_parent,
                    "reason": "missing date prefix (multi-day trip)", "details": details,
                })

    # 3b. Tioman group photos: rename parent folder with EXIF date
    tioman_src = s_root / TIOMAN_PATH
    log(f"  Tioman: {tioman_src}")
    if not tioman_src.is_dir():
        log("    - folder not found (already renamed?) - skipping")
    else:
        start, end, total, sampled, exif_count, method = date_range_for_folders(
            [tioman_src], raw_exts, processed_exts, files_per_dir, workers, log)
        if not start:
            log("    ! Could not determine a date - skipping")
        else:
            new_name = _format_name(start, end, TIOMAN_LABEL)
            details = (f"{start.isoformat()}"
                       + (f" .. {end.isoformat()}" if end and end > start else "")
                       + f" ({method} from {exif_count}/{sampled} sampled photos, {total} media files)")
            log(f"    Date range: {details}")
            log(f"    Rename -> {new_name}")
            add_rename(tioman_src, new_name, "missing date prefix", details)

    return actions


def list_empty_candidates(s_root: Path, j_root: Path, raw_exts: set, processed_exts: set, log=print):
    """Report empty/utility folders (read-only; never deletes)."""
    media_exts = raw_exts | processed_exts
    rows = []
    for root_key, rel_path in EMPTY_CANDIDATES:
        path = _root_path(root_key, s_root, j_root) / rel_path
        if not path.is_dir():
            continue
        count = count_media_files(path, media_exts)
        is_utility = path.name.lower() in UTILITY_FOLDER_NAMES
        rows.append((path, count, is_utility))
    log("Empty / utility folders (for safe manual deletion or exclusion):")
    if not rows:
        log("  (none found)")
    for path, count, is_utility in rows:
        tag = "empty" if count == 0 else f"{count} media file(s)"
        if is_utility:
            tag += ", utility folder"
        log(f"  [{tag}] {path}")
    return rows


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def apply_plan(actions: list, log=print) -> int:
    failures = 0
    for action in actions:
        try:
            if action["kind"] == "rename":
                os.rename(action["src"], action["dest"])
                log(f"  Renamed: {action['src']} -> {action['dest'].name}")
            elif action["kind"] == "combine":
                dest = action["dest"]
                dest.mkdir()
                for src in action["sources"]:
                    os.rename(src, dest / src.name)
                log(f"  Combined: {len(action['sources'])} folder(s) -> {dest}")
        except OSError as exc:
            failures += 1
            log(f"  ! Failed: {action.get('src', action.get('dest'))}: {exc}")
    return failures


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Normalise PhotoVault shoot folder names (dry-run first).")
    parser.add_argument("--dry-run", action="store_true", help="Preview planned changes without modifying anything.")
    parser.add_argument("--s-root", default=str(DEFAULT_S_ROOT), help="PhotoVault S: root (default: S:/).")
    parser.add_argument("--j-root", default=str(DEFAULT_J_ROOT), help="PhotoVault J: root.")
    parser.add_argument("--files-per-dir", type=int, default=4,
                        help="EXIF sample size per directory (default: 4; keeps slow drives fast).")
    parser.add_argument("--workers", type=int, default=8, help="Parallel EXIF reads (default: 8).")
    args = parser.parse_args(argv)

    s_root = Path(args.s_root)
    j_root = Path(args.j_root)
    cfg = load_config()
    raw_exts = _extension_set(cfg.get("raw_extensions", []))
    processed_exts = _extension_set(cfg.get("processed_extensions", []))

    print("=" * 78)
    print("DRY RUN - no folders will be renamed or deleted" if args.dry_run
          else "APPLYING folder renames (empty folders are only listed, never deleted)")
    print("=" * 78)

    print("\nBuilding plan (reading EXIF dates where needed)...")
    actions = build_plan(s_root, j_root, raw_exts, processed_exts,
                         args.files_per_dir, args.workers)

    print("\nPlanned changes:")
    if not actions:
        print("  (none)")
    for i, action in enumerate(actions, 1):
        if action["kind"] == "rename":
            print(f"  {i}. RENAME [{action['reason']}]")
            print(f"       {action['src']}")
            print(f"    -> {action['dest']}")
        else:
            print(f"  {i}. COMBINE [{action['reason']}]")
            for src in action["sources"]:
                print(f"       {src}")
            print(f"    -> {action['dest']}")
        if action.get("details"):
            print(f"       ({action['details']})")

    print()
    list_empty_candidates(s_root, j_root, raw_exts, processed_exts)

    if args.dry_run:
        print(f"\nDry run complete: {len(actions)} action(s) planned. Nothing was changed.")
        return 0

    if not actions:
        print("\nNothing to do.")
        return 0
    print(f"\nApplying {len(actions)} action(s)...")
    failures = apply_plan(actions)
    if failures:
        print(f"Finished with {failures} failure(s).")
        return 1
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
