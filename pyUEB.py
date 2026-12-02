#!/usr/bin/env python3
"""
Incremental Unreal Project Backup

Goal:
- Produce FAST backups of an Unreal Engine project folder
- Include whats needed for FULL recovery:
  - Content/, Config/, Source/, Plugins/, *.uproject
  - .git (so the backup remains a usable repo snapshot)
  - solution/project files (optional, but tiny vs Content)
- Exclude files/folders that Unreal can regenerate safely:
  - DerivedDataCache/, Intermediate/, Binaries/
  - Saved/ (usually big and regeneratable; can be included via flag)
  - Build/ (often not required; can be included via flag)

Backup style:
- Incremental mirror copy:
  - Only copy files that changed (based on size + modified time)
  - Keeps backup-only files unless --delete is enabled

PowerShell examples (double backslash for example only):
  python backup_unreal.py "D:\\repo\\UE5.7.1\\[projectName]" "J:\\Backups" --dry-run --verbose
  python backup_unreal.py "D:\\repo\\UE5.7.1\\[projectName]" "J:\\Backups"  
  python backup_unreal.py "D:\\repo\\UE5.7.1\\[projectName]" "J:\\Backups" --full   (forces refresh copies, probably never really needed)
  python backup_unreal.py "D:\\repo\\UE5.7.1\\[projectName]" "J:\\Backups" --full --include-saved --include-build (refresh + include Saved and Build (rare))

"""

import argparse
import fnmatch
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path


# -----------------------------------------------------------------------------
# Default excludes optimized for:
# - FAST backups and minimal recovery steps
# - We DO NOT exclude .git by default
# - Saved/ and Build/ are excluded by default but can be included via flags.
# -----------------------------------------------------------------------------
DEFAULT_EXCLUDES = [
    "Binaries/",
    "DerivedDataCache/",
    "Intermediate/",
    "Plugins/*/Intermediate/",
    ".vs/",
    ".idea/",
    ".vscode/",
    "*.VC.db",
    "*.VC.opendb",
]

# -----------------------------------------------------------------------------
# Folder size helper
# This walks the directory tree. Only used when --size-summary is enabled,
# and only for pruned folders 
# -----------------------------------------------------------------------------
def get_folder_size_bytes(folder: Path) -> int:
    total = 0
    try:
        for root, _, files in os.walk(folder):
            for name in files:
                fp = Path(root) / name
                try:
                    total += fp.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total

# -----------------------------------------------------------------------------
# Human readable size formatting
# -----------------------------------------------------------------------------
def format_bytes(num_bytes: int) -> str:
    """
    Convert bytes to a human-readable string.
    """
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024:
            return f"{num_bytes:.2f} {unit}"
        num_bytes /= 1024

    return f"{num_bytes:.2f} PB"

# -----------------------------------------------------------------------------
# Normalize relative paths to forward slash form so matching behaves the same
# on Windows and Linux e.g.(Content\\Foo\\Bar.uasset" -> "Content/Foo/Bar.uasset)
# -----------------------------------------------------------------------------
def norm_rel(rel: str) -> str:    
    return rel.replace("\\", "/")

# -----------------------------------------------------------------------------
# Optional per-project ignore file: .backupignore
# Put .backupignore in the project root to add patterns without modifying code.
# Format:
# - One pattern per line
# - Blank lines and lines starting with # are ignored
# - Directory patterns should end with "/"
# - Wildcards are supported (fnmatch)
# Example .backupignore:
#   # Exclude huge local media not needed for recovery
#    Content/Movies/
#    Docs/Temp/
#    *.tmp
# -----------------------------------------------------------------------------
def load_ignore_file(project_root: Path) -> list[str]:    
    ignore_path = project_root / ".backupignore"
    if not ignore_path.exists():
        return []

    patterns: list[str] = []
    for line in ignore_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)

    return patterns

# -----------------------------------------------------------------------------
# True if rel path matches any pattern.
# Rules:
#  - Directory patterns end in "/": literal paths match by prefix, and wildcard
#    paths match directories during traversal so their contents can be pruned.
#  - Other patterns use fnmatch: "*.sln", "Config/*.ini", etc.
# -----------------------------------------------------------------------------
def match_any(rel: str, patterns: list[str]) -> bool:
    rel = norm_rel(rel)

    for pat in patterns:
        pat_norm = norm_rel(pat.strip())
        if not pat_norm:
            continue

        if pat_norm.endswith("/"):
            if rel == pat_norm[:-1] or rel.startswith(pat_norm):
                return True
            if rel.endswith("/") and fnmatch.fnmatch(rel, pat_norm):
                return True
        else:
            if fnmatch.fnmatch(rel, pat_norm):
                return True

    return False

# -----------------------------------------------------------------------------
# Incremental copy:
#  - copy if destination missing
#  - copy if file size differs
#  - copy if modified time differs (rounded to seconds)
# This is intentionally fast and "good enough" for backup mirroring.
# -----------------------------------------------------------------------------
def should_copy(src: Path, dst: Path) -> bool:
    if not dst.exists():
        return True

    try:
        s = src.stat()
        d = dst.stat()
    except FileNotFoundError:
        return True

    if s.st_size != d.st_size:
        return True

    return int(s.st_mtime) != int(d.st_mtime)


@dataclass
class Stats:
    scanned: int = 0        # eligible files encountered
    copied: int = 0         # files copied (changed/new)
    skipped: int = 0        # files skipped (unchanged)
    excluded: int = 0       # excluded dirs + excluded files
    bytes_copied: int = 0   # total size of copied / would-copy files
    bytes_skipped: int = 0  # total size of eligible but unchanged files
    bytes_excluded: int = 0 # total size excluded by pattern
    failed: int = 0         # files that failed to copy (permissions, locks)

@dataclass(frozen=True)
class Extra:
    source: Path
    destination: Path
    database: bool


def load_backup_config(source: Path, target: Path) -> tuple[set[Path], list[Extra]]:
    config_path = source / ".pyueb.json"
    if not config_path.exists():
        return set(), []

    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or set(config) - {"include", "extra"}:
        raise ValueError("Expected a config object with optional include and extra lists.")

    def entries(key):
        values = config.get(key, [])
        if not isinstance(values, list):
            raise ValueError(f"{key} must be a list.")
        return values

    def relative_path(value):
        if not isinstance(value, str):
            raise ValueError("Expected a relative path string.")
        path = Path(value)
        if path.anchor or not path.parts or ".." in path.parts or ":" in value:
            raise ValueError(f"Expected a relative path inside the backup: {value}")
        return path

    includes = set()
    for value in entries("include"):
        path = relative_path(value)
        if not (source / path).is_file() or not (source / path).resolve().is_relative_to(source):
            raise ValueError(f"Included project file is missing or outside the project: {path}")
        includes.add(path)

    extras = []
    reserved = [(target / source.name).resolve()]
    for item in entries("extra"):
        if not isinstance(item, dict) or not {"source", "destination"} <= item.keys() or item.keys() - {"source", "destination", "database"}:
            raise ValueError("Each extra requires source and destination, with an optional database flag.")
        if not isinstance(item["source"], str) or not item["source"].strip():
            raise ValueError("An extra source must be a nonempty path string.")
        path = (source / item["source"]).resolve()
        destination = (target / relative_path(item["destination"])).resolve()
        database = item.get("database", False)
        if not isinstance(database, bool):
            raise ValueError("database must be true or false.")
        if not path.is_file() and not (not database and path.is_dir()):
            raise ValueError(f"Required backup source is missing or has the wrong type: {path}")
        if path.is_relative_to(target) or target.is_relative_to(path):
            raise ValueError(f"Extra source overlaps the backup target: {path}")
        if not destination.is_relative_to(target) or destination == target or any(
            destination.is_relative_to(other) or other.is_relative_to(destination)
            for other in reserved
        ):
            raise ValueError(f"Extra destination overlaps another backup path or escapes the target: {destination}")
        reserved.append(destination)
        extras.append(Extra(path, destination, database))

    return includes, extras


@contextmanager
def offline_database(source: Path):
    """Hold a Windows read handle that denies writes and deletion during the copy."""
    if os.name != "nt":
        raise OSError("Offline database copying is supported on Windows only.")

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    generic_read = 0x80000000
    share_read = 1
    open_existing = 3
    handle = open_file(str(source), generic_read, share_read, None, open_existing, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        for suffix in ("-wal", "-journal"):
            sidecar = source.with_name(source.name + suffix)
            try:
                size = sidecar.stat().st_size
            except FileNotFoundError:
                continue
            if size:
                raise OSError(f"Database has a nonempty transaction file: {sidecar}")
        yield
    finally:
        close_handle(handle)


def copy_file(source: Path, destination: Path):
    """Stage next to the destination so replacement stays on the same filesystem."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as staged:
        temporary_path = Path(staged.name)
    try:
        shutil.copy2(source, temporary_path)
        # Windows cannot replace a read-only destination, such as a Git object.
        original_mode = None
        if os.name == "nt":
            try:
                mode = destination.stat().st_mode
                if not mode & stat.S_IWRITE:
                    destination.chmod(mode | stat.S_IWRITE)
                    original_mode = mode
            except FileNotFoundError:
                pass
        try:
            temporary_path.replace(destination)
        except OSError:
            if original_mode is not None:
                destination.chmod(original_mode)
            raise
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except PermissionError:
            # copy2 can mark the staging file read-only before a failed replace.
            temporary_path.chmod(stat.S_IREAD | stat.S_IWRITE)
            temporary_path.unlink()


# -----------------------------------------------------------------------------
# Backup a project folder to: <target>/<ProjectFolderName>/
#  - Walk the source tree
#  - Prune excluded directories early (big speed win)
#  - Copy only changed files
#  - If force_copy=True, copy all eligible files (FULL backup mode)
# -----------------------------------------------------------------------------
def backup_project(source: Path, target: Path, excludes: list[str], dry_run: bool, verbose: bool, force_copy: bool, size_summary: bool, delete: bool = False) -> int:
    stats = Stats()

    source = source.resolve()
    target = target.resolve()

    if not source.is_dir():
        raise ValueError(f"Source is not a directory: {source}")
    if delete and not any(path.is_file() for path in source.glob("*.uproject")):
        raise ValueError("--delete requires a .uproject file in the source directory.")
    includes, extras = load_backup_config(source, target)

    # Keep backups clean: each project gets its own folder under target
    target_root = (target / source.name).resolve()
    if delete and target_root != target / source.name:
        raise ValueError("--delete requires a project backup directory without redirection.")
    if not target_root.is_relative_to(target) or target_root == target or (
        target_root.is_relative_to(source) or source.is_relative_to(target_root)
    ):
        raise ValueError(f"Project backup overlaps the source or escapes the target: {target_root}")
    if not dry_run:
        target_root.mkdir(parents=True, exist_ok=True)

    ignore_file_patterns = load_ignore_file(source)
    all_excludes = excludes + ignore_file_patterns

    if verbose:
        print("=== Backup Config ===")
        print(f"Source: {source}")
        print(f"Target: {target_root}")
        print("Excludes:")
        for p in all_excludes:
            print(f"  - {p}")
        print("=====================\n")

    def record_failure(error):
        stats.failed += 1
        print(f"[FAILED] {error}")

    def back_up_file(src_file, dst_file, label, database=False):
        stats.scanned += 1
        try:
            with offline_database(src_file) if database else nullcontext():
                if force_copy or database or should_copy(src_file, dst_file):
                    size = src_file.stat().st_size
                    if dry_run:
                        print(f"[WOULD COPY] {label}")
                    else:
                        copy_file(src_file, dst_file)
                        if verbose:
                            print(f"[COPIED] {label}")
                    stats.copied += 1
                    stats.bytes_copied += size
                else:
                    stats.bytes_skipped += src_file.stat().st_size
                    stats.skipped += 1
                    if verbose:
                        print(f"[SKIP] {label}")
        except OSError as error:
            record_failure(f"{src_file}: {error}")

    for root, dirs, files in os.walk(source, onerror=record_failure):
        root_p = Path(root)
        rel_root = norm_rel(str(root_p.relative_to(source)))

        # Prune excluded directories so os.walk doesn't traverse them
        pruned_dirs = []
        for d in list(dirs):
            rel_dir = norm_rel(str(Path(rel_root) / d)) + "/"
            if match_any(rel_dir, all_excludes):
                pruned_dirs.append(d)
                stats.excluded += 1

                # Optionally compute excluded folder size (expensive)
                if size_summary:
                    try:
                        excluded_dir = Path(rel_dir)
                        included_bytes = sum(
                            (source / path).stat().st_size
                            for path in includes
                            if path.is_relative_to(excluded_dir)
                        )
                        stats.bytes_excluded += get_folder_size_bytes(root_p / d) - included_bytes
                    except OSError:
                        pass
        for d in pruned_dirs:
            dirs.remove(d)

        # Ensure destination directory exists
        dst_dir = target_root / (Path(rel_root) if rel_root != "." else Path())
        if not dry_run:
            dst_dir.mkdir(parents=True, exist_ok=True)

        for f in files:
            src_file = root_p / f
            rel_file = norm_rel(str(src_file.relative_to(source)))

            # Exclude files by pattern
            if Path(rel_file) in includes:
                continue
            if match_any(rel_file, all_excludes):
                stats.excluded += 1
                try:
                    stats.bytes_excluded += src_file.stat().st_size
                except OSError:
                    pass
                if verbose:
                    print(f"[EXCLUDE] {rel_file}")
                continue

            back_up_file(src_file, target_root / Path(rel_file), rel_file)

    for path in sorted(includes):
        print(f"[INCLUDE] {source / path} -> {target_root / path}")
        back_up_file(source / path, target_root / path, path)

    for extra in extras:
        copied_before = stats.bytes_copied
        print(f"[EXTRA] {extra.source} -> {extra.destination}")
        if extra.source.is_dir():
            for root, _, files in os.walk(extra.source, onerror=record_failure):
                folder = Path(root)
                destination = extra.destination / folder.relative_to(extra.source)
                if not dry_run:
                    destination.mkdir(parents=True, exist_ok=True)
                for name in files:
                    back_up_file(folder / name, destination / name, destination / name)
        else:
            back_up_file(extra.source, extra.destination, extra.destination, extra.database)
        print(f"[EXTRA SIZE] {format_bytes(stats.bytes_copied - copied_before)}")

    if delete:
        deleted = deleted_bytes = 0
        candidates = []
        if not stats.failed and target_root.is_dir():
            deletion_excludes = all_excludes + [".git/", ".git"]
            for root, dirs, files in os.walk(target_root, onerror=record_failure):
                folder = Path(root)
                for name in dirs[:]:
                    path = folder / name
                    relative_dir = path.relative_to(target_root).as_posix() + "/"
                    if match_any(relative_dir, deletion_excludes) or path.resolve() != path:
                        dirs.remove(name)
                for name in files:
                    path = folder / name
                    relative = path.relative_to(target_root)
                    if match_any(relative.as_posix(), deletion_excludes):
                        continue
                    try:
                        metadata = path.lstat()
                        attributes = getattr(metadata, "st_file_attributes", 0)
                        if not stat.S_ISREG(metadata.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        try:
                            (source / relative).lstat()
                        except FileNotFoundError:
                            candidates.append((path, relative, metadata.st_size))
                    except OSError as error:
                        record_failure(f"{path}: {error}")
        if stats.failed:
            print("[DELETE SKIPPED] Backup or deletion scan reported failures.")
        else:
            for path, relative, size in candidates:
                try:
                    # Recheck the source and destination after planning the deletion.
                    if path.resolve() != path:
                        raise OSError("Backup file is redirected")
                    try:
                        (source / relative).lstat()
                        continue
                    except FileNotFoundError:
                        pass
                    if not dry_run:
                        path.unlink()
                    print(f"[{'WOULD DELETE' if dry_run else 'DELETED'}] {relative.as_posix()} ({size:,} bytes)")
                    deleted += 1
                    deleted_bytes += size
                except OSError as error:
                    record_failure(f"{path}: {error}")
        print(f"{'Would delete' if dry_run else 'Deleted'}: {deleted:,} files ({format_bytes(deleted_bytes)})")

    print("\n=== Backup Summary ===")
    print(f"Mode:     {'FULL' if force_copy else 'INCREMENTAL'}")
    print(f"Source:   {source}")
    print(f"Target:   {target_root}")
    print(f"Scanned:  {stats.scanned}")
    print(f"{'Would copy' if dry_run else 'Copied'}: {stats.copied}")
    print(f"Skipped:  {stats.skipped}")
    print(f"Excluded: {stats.excluded}")
    print(f"Failed:   {stats.failed}")
    print(f"Size:     {format_bytes(stats.bytes_copied)}")

    if size_summary:
        total_eligible = stats.bytes_copied + stats.bytes_skipped
        total_seen = total_eligible + stats.bytes_excluded
        delta_eligible_not_copied = total_eligible - stats.bytes_copied

        print(f"Eligible: {format_bytes(total_eligible)}")
        print(f"Avoided:  {format_bytes(stats.bytes_excluded)}")
        print(f"Total:    {format_bytes(total_seen)}")
        print(f"Delta:    {format_bytes(delta_eligible_not_copied)}")
    else:
        print("Size summary: disabled (use --size-summary)")

    if dry_run:
        print("[DRY RUN] No files were changed." if delete else "[DRY RUN] No files were copied.")

    return int(stats.failed > 0)

# -----------------------------------------------------------------------------
# 
# -----------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Fast incremental backup for Unreal Engine project folders.")
    ap.add_argument("source", help="Path to UE project folder (contains .uproject).")
    ap.add_argument("target", help="Directory where backups should be stored.")
    ap.add_argument("--full", action="store_true", help="FULL backup mode: copy all eligible files (ignores incremental checks).")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without copying files.")
    ap.add_argument("--delete", action="store_true", help="Remove eligible backup-only project files after a successful copy pass.")
    ap.add_argument("--verbose", action="store_true", help="Print excludes and per-file decisions.")
    ap.add_argument("--size-summary", action="store_true", help="Compute excluded folder sizes for detailed size/delta reporting (slower).")
    # Saved/ and Build/ are excluded by default for speed. Can include them if needed.
    ap.add_argument("--include-saved", action="store_true", help="Include Saved/ (logs, autosaves, local saves). Usually large.")
    ap.add_argument("--include-build", action="store_true", help="Include Build/ (often not required for recovery).")

    # For future: if ever ran against a parent folder that includes Engine/
    ap.add_argument("--exclude-engine", action="store_true", help="Exclude Engine/ if it exists UNDER the source folder.")

    args = ap.parse_args()

    excludes = list(DEFAULT_EXCLUDES)
    
    if not args.include_saved:
        excludes.append("Saved/")
    if not args.include_build:
        excludes.append("Build/")
    if args.exclude_engine:
        excludes.append("Engine/")

    try:
        return backup_project(
            source=Path(args.source),
            target=Path(args.target),
            excludes=excludes,
            dry_run=args.dry_run,
            verbose=args.verbose,
            force_copy=args.full,
            size_summary=args.size_summary,
            delete=args.delete,
        )
    except (OSError, ValueError) as error:
        ap.exit(1, f"Backup failed: {error}\n")

# -----------------------------------------------------------------------------
# 
# -----------------------------------------------------------------------------
if __name__ == "__main__":
    raise SystemExit(main())
