"""Read, audit and delta-inject Warcraft III map archives (.w3x / .w3m) via StormLib.

A .w3x file is a 512-byte "HM3W" map header followed by an MPQ archive.

Why this module never rebuilds an archive from scratch: writing a fresh MPQ
from extracted files drops the HM3W header and the original hash/block table
and sector layout that the World Editor produced. Maps rebuilt that way were
observed to run with heavy FPS drops in Reforged. ``inject`` therefore copies
an existing, editor-saved ("pristine") map and replaces only the changed files
inside it in one pass (SFileAddFileEx with MPQ_FILE_REPLACEEXISTING).
"""

import ctypes
import ctypes.util
import errno
import fnmatch
import hashlib
import json
import os
import shutil
import struct
import zlib

from . import slk as slkmod
from .textfiles import crlf_problem, split_lines

STREAM_FLAG_READ_ONLY = 0x00000100
MPQ_FILE_IMPLODE = 0x00000100
MPQ_FILE_COMPRESS = 0x00000200
MPQ_FILE_ENCRYPTED = 0x00010000
MPQ_FILE_SINGLE_UNIT = 0x01000000
MPQ_FILE_SECTOR_CRC = 0x04000000
MPQ_FILE_REPLACEEXISTING = 0x80000000
MPQ_COMPRESSION_ZLIB = 0x02
MPQ_COMPRESSION_NEXT_SAME = 0xFFFFFFFF
SFILE_INVALID_SIZE = 0xFFFFFFFF
SPECIAL_FILES = ("(listfile)", "(attributes)", "(signature)", "(user data)")

STORMLIB_CANDIDATES = (
    "/opt/homebrew/lib/libstorm.dylib",
    "/opt/homebrew/lib/libStorm.dylib",
    "/usr/local/lib/libstorm.dylib",
    "/usr/local/lib/libStorm.dylib",
    "/usr/lib/libstorm.so",
    "/usr/local/lib/libstorm.so",
    "/usr/lib/x86_64-linux-gnu/libstorm.so",
    "/usr/lib/aarch64-linux-gnu/libstorm.so",
)

_MAX_PATH = 1024  # StormPort.h value on macOS and Linux


class MpqError(Exception):
    pass


class _FindData(ctypes.Structure):
    _fields_ = [
        ("cFileName", ctypes.c_char * _MAX_PATH),
        ("szPlainName", ctypes.c_char_p),
        ("dwHashIndex", ctypes.c_uint32),
        ("dwBlockIndex", ctypes.c_uint32),
        ("dwFileSize", ctypes.c_uint32),
        ("dwFileFlags", ctypes.c_uint32),
        ("dwCompSize", ctypes.c_uint32),
        ("dwFileTimeLo", ctypes.c_uint32),
        ("dwFileTimeHi", ctypes.c_uint32),
        ("lcLocale", ctypes.c_uint32),
    ]


def find_stormlib():
    """Return the StormLib path: $STORMLIB_PATH, a common location, or find_library()."""
    env = os.environ.get("STORMLIB_PATH")
    if env:
        if not os.path.isfile(env):
            raise MpqError("STORMLIB_PATH points to a missing file: %s" % env)
        return env
    for path in STORMLIB_CANDIDATES:
        if os.path.isfile(path):
            return path
    for name in ("storm", "Storm", "StormLib"):
        found = ctypes.util.find_library(name)
        if found:
            return found
    raise MpqError(
        "StormLib not found. Install it (macOS: 'brew install stormlib'; Linux: build "
        "https://github.com/ladislav-zezula/StormLib as a shared library) or set "
        "STORMLIB_PATH to the libstorm .dylib/.so file."
    )


_STORM = None


def load_stormlib():
    global _STORM
    if _STORM is not None:
        return _STORM
    path = find_stormlib()
    try:
        storm = ctypes.CDLL(path)
    except OSError as exc:
        raise MpqError("could not load StormLib from %s: %s" % (path, exc))
    vp, u32, cp = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p
    storm.SFileOpenArchive.argtypes = [cp, u32, u32, ctypes.POINTER(vp)]
    storm.SFileOpenArchive.restype = ctypes.c_bool
    storm.SFileCloseArchive.argtypes = [vp]
    storm.SFileCloseArchive.restype = ctypes.c_bool
    storm.SFileOpenFileEx.argtypes = [vp, cp, u32, ctypes.POINTER(vp)]
    storm.SFileOpenFileEx.restype = ctypes.c_bool
    storm.SFileGetFileSize.argtypes = [vp, ctypes.POINTER(u32)]
    storm.SFileGetFileSize.restype = u32
    storm.SFileReadFile.argtypes = [vp, vp, u32, ctypes.POINTER(u32), vp]
    storm.SFileReadFile.restype = ctypes.c_bool
    storm.SFileCloseFile.argtypes = [vp]
    storm.SFileCloseFile.restype = ctypes.c_bool
    storm.SFileHasFile.argtypes = [vp, cp]
    storm.SFileHasFile.restype = ctypes.c_bool
    storm.SFileFindFirstFile.argtypes = [vp, cp, ctypes.POINTER(_FindData), cp]
    storm.SFileFindFirstFile.restype = vp
    storm.SFileFindNextFile.argtypes = [vp, ctypes.POINTER(_FindData)]
    storm.SFileFindNextFile.restype = ctypes.c_bool
    storm.SFileFindClose.argtypes = [vp]
    storm.SFileFindClose.restype = ctypes.c_bool
    storm.SFileAddFileEx.argtypes = [vp, cp, cp, u32, u32, u32]
    storm.SFileAddFileEx.restype = ctypes.c_bool
    if hasattr(storm, "SErrGetLastError"):
        storm.SErrGetLastError.argtypes = []
        storm.SErrGetLastError.restype = u32
    storm.toolkit_path = path
    _STORM = storm
    return storm


# StormLib-specific codes on POSIX builds (StormPort.h / StormLib.h)
_STORM_ERRORS = {
    1000: "not an MPQ archive or unsupported format",
    1001: "no more files",
    1002: "unexpected end of file",
    1003: "cannot complete",
    1004: "archive is corrupt",
    1005: "buffer overflow",
    1006: "invalid data",
    10001: "unknown file key (encrypted file without a known name)",
    10002: "sector checksum mismatch",
}


def _last_error(storm):
    if not hasattr(storm, "SErrGetLastError"):
        return "unknown error"
    code = storm.SErrGetLastError()
    if code == errno.ENOSPC:  # ERROR_DISK_FULL
        return "error %d: the MPQ hash table is full (no free slot for a new file name)" % code
    if code in _STORM_ERRORS:
        return "error %d: %s" % (code, _STORM_ERRORS[code])
    try:
        return "error %d: %s" % (code, os.strerror(code))
    except ValueError:
        return "error %d" % code


def _enc(name):
    return name.encode("utf-8", errors="surrogateescape")


def _dec(raw):
    return raw.decode("utf-8", errors="surrogateescape")


def mpq_name(name):
    """MPQ names use backslashes."""
    return name.replace("/", "\\")


class MpqArchive(object):
    """Minimal StormLib wrapper. Opens read-only unless writable=True."""

    def __init__(self, path, writable=False):
        self.storm = load_stormlib()
        self.path = path
        self.handle = ctypes.c_void_p()
        flags = 0 if writable else STREAM_FLAG_READ_ONLY
        if not os.path.isfile(path):
            raise MpqError("archive not found: %s" % path)
        if not self.storm.SFileOpenArchive(os.fsencode(path), 0, flags, ctypes.byref(self.handle)):
            raise MpqError("StormLib could not open %s (%s)" % (path, _last_error(self.storm)))

    def close(self):
        if self.handle:
            ok = self.storm.SFileCloseArchive(self.handle)
            self.handle = ctypes.c_void_p()
            if not ok:
                raise MpqError("closing %s failed (%s)" % (self.path, _last_error(self.storm)))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def has(self, name):
        return bool(self.storm.SFileHasFile(self.handle, _enc(mpq_name(name))))

    def read(self, name):
        """Return the file bytes, or None if the archive has no such file."""
        h_file = ctypes.c_void_p()
        if not self.storm.SFileOpenFileEx(self.handle, _enc(mpq_name(name)), 0, ctypes.byref(h_file)):
            return None
        try:
            size = self.storm.SFileGetFileSize(h_file, None)
            if size == SFILE_INVALID_SIZE:
                raise MpqError("could not get the size of %s" % name)
            buf = ctypes.create_string_buffer(max(size, 1))
            got = ctypes.c_uint32()
            self.storm.SFileReadFile(h_file, buf, size, ctypes.byref(got), None)
            if got.value != size:
                raise MpqError("short read on %s: %d of %d bytes (%s)" % (
                    name, got.value, size, _last_error(self.storm)))
            return buf.raw[:size]
        finally:
            self.storm.SFileCloseFile(h_file)

    def list(self, mask="*"):
        """Return [{name, size, comp_size, flags}] using the archive's (listfile)."""
        data = _FindData()
        h_find = self.storm.SFileFindFirstFile(self.handle, _enc(mask), ctypes.byref(data), None)
        if not h_find:
            return []
        entries = []
        try:
            while True:
                entries.append({
                    "name": _dec(data.cFileName),
                    "size": data.dwFileSize,
                    "comp_size": data.dwCompSize,
                    "flags": data.dwFileFlags,
                })
                if not self.storm.SFileFindNextFile(h_find, ctypes.byref(data)):
                    break
        finally:
            self.storm.SFileFindClose(h_find)
        return entries

    def add_file(self, disk_path, name, compress=False):
        flags = MPQ_FILE_REPLACEEXISTING
        compression = 0
        compression_next = 0
        if compress:
            flags |= MPQ_FILE_COMPRESS
            compression = MPQ_COMPRESSION_ZLIB
            compression_next = MPQ_COMPRESSION_NEXT_SAME
        ok = self.storm.SFileAddFileEx(self.handle, os.fsencode(disk_path), _enc(mpq_name(name)),
                                       flags, compression, compression_next)
        if not ok:
            raise MpqError("could not add %s (%s)" % (name, _last_error(self.storm)))


def flag_letters(flags):
    out = ""
    out += "C" if flags & MPQ_FILE_COMPRESS else "-"
    out += "I" if flags & MPQ_FILE_IMPLODE else "-"
    out += "E" if flags & MPQ_FILE_ENCRYPTED else "-"
    out += "S" if flags & MPQ_FILE_SINGLE_UNIT else "-"
    return out


def file_hashes(path):
    """Return {"checksum": CRC32 hex, "sha1": SHA-1 hex} of a file."""
    crc = 0
    sha1 = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            crc = zlib.crc32(chunk, crc)
            sha1.update(chunk)
    return {"checksum": "%08x" % (crc & 0xFFFFFFFF), "sha1": sha1.hexdigest()}


# --- audit --------------------------------------------------------------------

_RACES = ("Human", "Orc", "Undead", "NightElf", "Neutral", "Campaign")
DEFAULT_TABLE_NAMES = (
    ["war3map.j", "Scripts\\war3map.j", "war3map.lua", "war3map.wts",
     "war3mapSkin.txt", "war3mapMisc.txt", "war3mapExtra.txt"]
    + ["Units\\%s.slk" % n for n in ("AbilityBuffData", "AbilityData", "DestructableData", "ItemData",
                                       "UnitAbilities", "UnitBalance", "UnitData", "UnitUI",
                                       "UnitWeapons", "UpgradeData")]
    + ["Units\\%s%s%s.txt" % (race, kind, part) for race in _RACES
       for kind in ("Unit", "Ability", "Upgrade") for part in ("Func", "Strings")]
    + ["Units\\%s.txt" % n for n in ("CommonAbilityFunc", "CommonAbilityStrings", "ItemFunc", "ItemStrings",
                                       "ItemAbilityFunc", "ItemAbilityStrings", "unitskin", "abilityskin",
                                       "itemskin", "upgradeskin", "destructableskin")]
)


def is_text_table(name):
    """Tables the game parses as CRLF text: any .slk/.wts, war3map*.txt, Units\\*.txt."""
    low = mpq_name(name).lower()
    if low.endswith((".slk", ".wts")):
        return True
    if low.endswith(".txt"):
        if "\\" not in low and low.startswith("war3map"):
            return True
        parts = low.split("\\")
        return len(parts) == 2 and parts[0] == "units"
    return False


def unitui_has_file_column(data):
    parsed = slkmod.parse_slk_lines(split_lines(data.decode("latin-1")), "UnitUI.slk")
    return "file" in parsed["headers"].values()


def read_map_header(path):
    """Parse the 512-byte HM3W header: (is_hm3w, map_name, flags, max_players, mpq_offset)."""
    with open(path, "rb") as f:
        head = f.read(65536)
    mpq_offset = None
    for off in range(0, len(head) - 3, 512):
        if head[off:off + 4] == b"MPQ\x1a":
            mpq_offset = off
            break
    if head[:4] != b"HM3W":
        return False, None, None, None, mpq_offset
    end = head.find(b"\x00", 8)
    name = head[8:end].decode("utf-8", errors="replace") if end > 8 else ""
    flags = max_players = None
    if end > 0 and end + 9 <= len(head):
        flags, max_players = struct.unpack_from("<II", head, end + 1)
    return True, name, flags, max_players, mpq_offset


def audit_archive(path, target="reforged", extra_names=()):
    """Read-only integrity audit. Returns (results, hashes); results = [(status, message)]."""
    results = []
    if not os.path.isfile(path):
        raise MpqError("archive not found: %s" % path)

    is_hm3w, map_name, flags, max_players, mpq_offset = read_map_header(path)
    if is_hm3w:
        detail = "map name %r, max players %s" % (map_name, max_players)
        results.append(("OK", "HM3W map header present (%s)" % detail))
    else:
        results.append(("FAIL", "missing 512-byte HM3W map header (file does not start with 'HM3W')"))
    if mpq_offset is None:
        results.append(("WARN", "no MPQ header found at a 512-byte boundary in the first 64 KB"))
    elif mpq_offset != 512:
        results.append(("WARN", "MPQ header at offset %d (editor-saved maps use 512)" % mpq_offset))
    else:
        results.append(("OK", "MPQ header at offset 512"))

    with MpqArchive(path) as archive:
        entries = [e for e in archive.list() if e["name"] not in SPECIAL_FILES]
        if entries:
            names = [e["name"] for e in entries]
            results.append(("OK", "%d files listed in (listfile)" % len(names)))
        else:
            names = [n for n in DEFAULT_TABLE_NAMES if archive.has(n)]
            results.append(("WARN", "no usable (listfile); checking %d well-known file names only" % len(names)))
        for extra in extra_names:
            if extra not in names:
                if archive.has(extra):
                    names.append(extra)
                else:
                    results.append(("FAIL", "required file missing: %s" % extra))

        # Map script
        script = archive.read("war3map.j")
        script_copy = archive.read("Scripts\\war3map.j")
        if script is not None and script_copy is not None:
            if script == script_copy:
                results.append(("OK", "war3map.j == Scripts\\war3map.j (%d bytes)" % len(script)))
            else:
                results.append(("FAIL", "war3map.j (%d bytes) differs from Scripts\\war3map.j (%d bytes); "
                                        "only one of them is loaded" % (len(script), len(script_copy))))
        elif script is not None or script_copy is not None:
            results.append(("OK", "JASS map script present"))
        elif archive.has("war3map.lua"):
            results.append(("OK", "Lua map script present (war3map.lua)"))
        else:
            results.append(("FAIL", "no map script (war3map.j / Scripts\\war3map.j / war3map.lua)"))

        # Text tables: CRLF, SYLK bounds, UnitUI "file" column
        crlf_ok = slk_ok = 0
        unitui_seen = False
        unique = {}
        for name in names:
            unique.setdefault(name.lower(), name)
        for _, name in sorted(unique.items()):
            if not is_text_table(name):
                continue
            data = archive.read(name)
            if data is None:
                continue
            problem = crlf_problem(data)
            if problem:
                results.append(("FAIL", "%s %s" % (name, problem)))
            else:
                crlf_ok += 1
            if name.lower().endswith(".slk"):
                parsed = slkmod.parse_slk_lines(split_lines(data.decode("latin-1")), name)
                bad = slkmod.bounds_problem(parsed)
                if bad:
                    results.append(("FAIL", bad))
                else:
                    slk_ok += 1
            if name.lower().endswith("\\unitui.slk") or name.lower() == "unitui.slk":
                unitui_seen = True
                has_file = unitui_has_file_column(data)
                if target == "reforged" and has_file:
                    results.append(("FAIL", "%s has the legacy 'file' column (crashes Reforged / patch 3.0+ "
                                            "on game start)" % name))
                elif target == "legacy" and not has_file:
                    results.append(("FAIL", "%s lacks the 'file' column that patch 1.26-1.28 needs for "
                                            "unit models" % name))
                else:
                    results.append(("OK", "%s 'file' column check passed (%s target)" % (name, target)))
        results.append(("OK", "%d text tables with clean CRLF line endings" % crlf_ok))
        results.append(("OK", "%d SLK tables with valid B;Y/X bounds" % slk_ok))
        if not unitui_seen:
            results.append(("INFO", "no Units\\UnitUI.slk in the archive"))

        # Names that differ only by case. MPQ hashing is case-insensitive, so
        # they resolve to the same entry; a mismatch would point to a broken archive.
        groups = {}
        for name in names:
            groups.setdefault(name.lower(), []).append(name)
        variants = [g for g in groups.values() if len(g) > 1]
        for group in variants:
            blobs = set(archive.read(n) for n in group)
            if len(blobs) > 1:
                results.append(("FAIL", "case variants differ: %s" % ", ".join(group)))
        if variants:
            results.append(("INFO", "%d listed names have case variants (same MPQ entry)" % len(variants)))

    return results, file_hashes(path)


# --- inject -------------------------------------------------------------------


def collect_dir(directory):
    """Return [(disk_path, mpq_name)] for every regular file under directory (no dotfiles)."""
    pairs = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith(".") or fn in SPECIAL_FILES:
                continue
            disk = os.path.join(root, fn)
            rel = os.path.relpath(disk, directory)
            pairs.append((disk, mpq_name(rel)))
    return pairs


def read_manifest(path):
    """Manifest lines: '<disk path> => <mpq name>'. Relative disk paths are relative to the manifest."""
    pairs = []
    base = os.path.dirname(os.path.abspath(path))
    with open(path, "r", encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=>" not in line:
                raise MpqError("%s:%d: expected '<disk path> => <mpq name>'" % (path, lineno))
            disk, name = (part.strip() for part in line.split("=>", 1))
            pairs.append((os.path.join(base, disk), mpq_name(name)))
    return pairs


def plan_injection(pairs, reference_path, force=False):
    """Return (to_inject, unchanged) after comparing disk files with the reference archive."""
    by_name = {}
    for disk, name in pairs:
        if not os.path.isfile(disk):
            raise MpqError("disk file not found: %s" % disk)
        if name in SPECIAL_FILES or not name or name.startswith("\\"):
            raise MpqError("refusing to inject reserved or invalid name: %r" % name)
        key = name.lower()
        if key in by_name and by_name[key][0] != disk:
            with open(by_name[key][0], "rb") as a, open(disk, "rb") as b:
                if a.read() != b.read():
                    raise MpqError("%s and %s both map to MPQ name %s (names are case-insensitive) "
                                   "but differ" % (by_name[key][0], disk, name))
            continue
        by_name[key] = (disk, name)

    to_inject, unchanged = [], []
    with MpqArchive(reference_path) as ref:
        for disk, name in by_name.values():
            if not force:
                with open(disk, "rb") as f:
                    if ref.read(name) == f.read():
                        unchanged.append((disk, name))
                        continue
            to_inject.append((disk, name))
    return to_inject, unchanged


def inject(target, pairs, base=None, in_place=False, compress=False, force=False, dry_run=False):
    """Single-pass delta injection. Returns (injected, unchanged, failures)."""
    if base:
        if not os.path.isfile(base):
            raise MpqError("base archive not found: %s" % base)
        if os.path.abspath(base) == os.path.abspath(target) or (
                os.path.exists(target) and os.path.samefile(base, target)):
            raise MpqError("--base and the target are the same file; the base must stay untouched")
    elif not in_place:
        raise MpqError("pass --base PRISTINE.w3x (copies it to the target first) or --in-place")
    elif not os.path.isfile(target):
        raise MpqError("target archive not found: %s" % target)

    reference = base or target
    to_inject, unchanged = plan_injection(pairs, reference, force=force)
    if dry_run:
        return to_inject, unchanged, []

    if base:
        shutil.copyfile(base, target)
    if not to_inject:
        return [], unchanged, []
    failures = []
    archive = MpqArchive(target, writable=True)
    try:
        for disk, name in to_inject:
            try:
                archive.add_file(disk, name, compress=compress)
            except MpqError as exc:
                failures.append((disk, name, str(exc)))
    finally:
        archive.close()

    # Read every injected file back and compare it with the disk copy.
    failed_names = set(f[1] for f in failures)
    injected = [p for p in to_inject if p[1] not in failed_names]
    with MpqArchive(target) as check:
        for disk, name in injected:
            with open(disk, "rb") as f:
                if check.read(name) != f.read():
                    failures.append((disk, name, "read-back mismatch after injection"))
    return injected, unchanged, failures


# --- extract ------------------------------------------------------------------


def safe_relpath(name):
    """Turn an MPQ name into a relative disk path, or None if it would escape the output dir."""
    parts = [p for p in mpq_name(name).split("\\")]
    if not parts or parts[0] == "" or any(p in ("", ".", "..") or ":" in p for p in parts):
        return None
    return os.path.join(*parts)


# --- CLI commands -------------------------------------------------------------


def cmd_audit(args):
    results, hashes = audit_archive(args.map, target=args.target, extra_names=args.require or ())
    size = os.path.getsize(args.map)
    print("MPQ AUDIT: %s (%s bytes)" % (args.map, format(size, ",")))
    failed = False
    for status, message in results:
        failed = failed or status == "FAIL"
        print("  [%s] %s" % (status, message))
    print(json.dumps(hashes, indent=2))
    print("RESULT: %s" % ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


def cmd_list(args):
    with MpqArchive(args.map) as archive:
        entries = archive.list()
    if args.pattern:
        pat = args.pattern.lower()
        entries = [e for e in entries if fnmatch.fnmatchcase(e["name"].lower(), pat)]
    entries.sort(key=lambda e: e["name"].lower())
    total = 0
    for e in entries:
        total += e["size"]
        print("%10d %10d %s  %s" % (e["size"], e["comp_size"], flag_letters(e["flags"]), e["name"]))
    print("%d files, %s bytes uncompressed (flags: C=compressed I=imploded E=encrypted S=single unit)" % (
        len(entries), format(total, ",")))
    if not entries:
        print("note: the archive has no usable (listfile), or nothing matched the pattern")
    return 0


def cmd_extract(args):
    with MpqArchive(args.map) as archive:
        names = list(args.names)
        if args.all or args.pattern:
            pat = (args.pattern or "*").lower()
            names += [e["name"] for e in archive.list()
                      if e["name"] not in SPECIAL_FILES and fnmatch.fnmatchcase(e["name"].lower(), pat)]
        if not names:
            raise MpqError("nothing to extract: pass file names, --pattern or --all")
        written = missing = 0
        for name in names:
            rel = safe_relpath(name)
            if rel is None:
                print("  [SKIP] unsafe name: %r" % name)
                continue
            data = archive.read(name)
            if data is None:
                print("  [MISSING] %s" % name)
                missing += 1
                continue
            dest = os.path.join(args.out, rel)
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
            written += 1
            if not args.quiet:
                print("  [OK] %s (%d bytes)" % (name, len(data)))
    print("extracted %d file(s) to %s, %d missing" % (written, args.out, missing))
    return 1 if missing else 0


def cmd_inject(args):
    pairs = [(disk, mpq_name(name)) for disk, name in (args.add or [])]
    if args.dir:
        pairs += collect_dir(args.dir)
    if args.manifest:
        pairs += read_manifest(args.manifest)
    if not pairs:
        raise MpqError("nothing to inject: use --add DISK NAME, --dir DIR or --manifest FILE")

    injected, unchanged, failures = inject(
        args.map, pairs, base=args.base, in_place=args.in_place, compress=args.compress,
        force=args.force, dry_run=args.dry_run)

    verb = "would inject" if args.dry_run else "injected"
    for disk, name in injected:
        print("  [%s] %s <- %s" % ("PLAN" if args.dry_run else "OK", name, disk))
    for disk, name, message in failures:
        print("  [FAIL] %s <- %s: %s" % (name, disk, message))
    print("%s %d file(s), %d unchanged and skipped, %d failed" % (verb, len(injected), len(unchanged), len(failures)))
    if args.dry_run:
        return 0
    print(json.dumps(file_hashes(args.map), indent=2))
    status = 1 if failures else 0
    if args.audit:
        results, _ = audit_archive(args.map, target=args.target)
        for st, message in results:
            print("  [%s] %s" % (st, message))
            if st == "FAIL":
                status = 1
    return status


def register(subparsers):
    p = subparsers.add_parser("mpq", help="audit, list, extract and delta-inject .w3x/.w3m archives")
    sub = p.add_subparsers(dest="mpq_cmd", metavar="COMMAND")
    sub.required = True

    p_au = sub.add_parser("audit", help="read-only integrity audit (header, script, CRLF, SLK bounds, UnitUI)")
    p_au.add_argument("map", help=".w3x/.w3m archive (opened read-only)")
    p_au.add_argument("--target", choices=("reforged", "legacy"), default="reforged",
                      help="reforged: UnitUI.slk must not have a 'file' column; legacy (1.26-1.28): must have it")
    p_au.add_argument("--require", action="append", metavar="NAME", help="fail if this archive file is missing")
    p_au.set_defaults(func=cmd_audit)

    p_ls = sub.add_parser("list", help="list archive files from (listfile)")
    p_ls.add_argument("map")
    p_ls.add_argument("--pattern", help="case-insensitive glob, e.g. 'units\\*.slk'")
    p_ls.set_defaults(func=cmd_list)

    p_ex = sub.add_parser("extract", help="extract files to a directory")
    p_ex.add_argument("map")
    p_ex.add_argument("names", nargs="*", help="archive names, e.g. war3map.j Units\\UnitUI.slk")
    p_ex.add_argument("--pattern", help="extract listed files matching this glob")
    p_ex.add_argument("--all", action="store_true", help="extract every listed file")
    p_ex.add_argument("--out", default="extracted", help="output directory (default: ./extracted)")
    p_ex.add_argument("--quiet", action="store_true")
    p_ex.set_defaults(func=cmd_extract)

    p_in = sub.add_parser("inject", help="copy a pristine map and replace only changed files (no rebuild)")
    p_in.add_argument("map", help="output archive (with --base) or archive to modify (with --in-place)")
    p_in.add_argument("--base", help="pristine editor-saved map; copied to MAP before injecting")
    p_in.add_argument("--in-place", action="store_true", help="modify MAP directly instead of copying --base")
    p_in.add_argument("--add", nargs=2, action="append", metavar=("DISK", "NAME"),
                      help="inject DISK file as archive NAME (repeatable)")
    p_in.add_argument("--dir", help="inject files under DIR, archive names = relative paths")
    p_in.add_argument("--manifest", help="text file with '<disk path> => <archive name>' lines")
    p_in.add_argument("--force", action="store_true", help="inject even if the archive copy is identical")
    p_in.add_argument("--compress", action="store_true",
                      help="store injected files zlib-compressed (default: uncompressed)")
    p_in.add_argument("--dry-run", action="store_true", help="show what would be injected, write nothing")
    p_in.add_argument("--audit", action="store_true", help="run 'mpq audit' on the result")
    p_in.add_argument("--target", choices=("reforged", "legacy"), default="reforged", help="audit target")
    p_in.set_defaults(func=cmd_inject)
