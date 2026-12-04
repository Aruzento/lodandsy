"""Disk usage and versioned metadata for automatic migration archives."""

import json
import os
import re
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from lodandsy.domain.module_values import validate_id

DATABASE_NAME = "project.sqlite3"
MIGRATION_MARKER = b"LODANDSY migration 1\n"
MANUAL_MARKER = b"LODANDSY manual backup"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
IN_MEMORY_DATABASE_BYTES = 16 * 1024**2
AUTO_NAME = re.compile(
    r"LODANDSY-before-(Card9(?:-Map1[012])?|Map1[012])-"
    r"(?:(?P<project>[0-9a-f-]{36})-r(?P<revision>[0-9]+)-)?[0-9a-f]{12}\.lodbackup"
)


@dataclass(frozen=True)
class BackupEntry:
    path: Path
    identity: tuple[int, int, int, int]
    project_id: str
    revision: int
    formats: str
    target: str
    legacy: bool

    @property
    def size(self):
        return self.identity[2]

    @property
    def modified_ns(self):
        return self.identity[3]


@dataclass(frozen=True)
class StorageUsage:
    world: int
    database: int
    originals: int
    map_cache: int
    backups: tuple[BackupEntry, ...]
    unreadable: int


def automatic_marker(project_id, revision, target):
    return MIGRATION_MARKER + json.dumps(
        {"project_id": project_id, "revision": revision, "target": target},
        separators=(",", ":"),
    ).encode("ascii")


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def file_identity(path):
    info = path.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Архив не является обычным отдельным файлом: {path.name}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def retry_archives(parent, marker, prefix):
    for path in sorted(parent.glob(prefix + "*.lodbackup")):
        try:
            file_identity(path)
            with zipfile.ZipFile(path) as bundle:
                if bundle.comment == marker:
                    yield path
        except (OSError, ValueError, zipfile.BadZipFile):
            continue


def inspect_backup(path, project_id, read_database, max_bytes, stopped):
    name = AUTO_NAME.fullmatch(path.name)
    if name is None or (name["project"] is not None and name["project"] != project_id):
        return None
    identity = file_identity(path)
    with zipfile.ZipFile(path) as bundle:
        if bundle.comment == MANUAL_MARKER:
            return None
        legacy = name["project"] is None
        if legacy:
            if bundle.comment:
                return None
        elif bundle.comment != automatic_marker(project_id, int(name["revision"]), name[1]):
            return None
        databases = [entry for entry in bundle.infolist() if entry.filename == DATABASE_NAME]
        if len(databases) != 1 or not 1 <= databases[0].file_size <= max_bytes:
            raise ValueError("Некорректная SQLite в архиве")
        database = _read_embedded_database(bundle, databases[0], read_database, stopped)
        if database is None:
            return None
        owner, revision, formats = database
        validate_id(owner)
    if owner != project_id:
        return None
    if (not legacy and revision != int(name["revision"])) or file_identity(path) != identity:
        raise ValueError("Архив изменился во время проверки")
    return BackupEntry(path, identity, owner, revision, formats, name[1], legacy)


def _read_embedded_database(bundle, entry, read_database, stopped):
    # Small databases can be inspected even when the disk has no space for a copy.
    # Only the database is read, the archived assets stay compressed.
    if stopped():
        return None
    with bundle.open(entry) as source:
        if entry.file_size <= IN_MEMORY_DATABASE_BYTES:
            return read_database(source.read())
        with tempfile.TemporaryDirectory(prefix="lodandsy-backup-info-") as directory:
            path = Path(directory) / DATABASE_NAME
            with path.open("xb") as target:
                while chunk := source.read(1024 * 1024):
                    if stopped():
                        return None
                    target.write(chunk)
            return read_database(path)


def scan_storage(root, project_id, read_database, max_bytes, stopped):
    world = database = originals = map_cache = 0
    pending = [root]
    while pending and not stopped():
        directory = pending.pop()
        try:
            if is_link(directory.lstat()):
                continue
            children = os.scandir(directory)
        except FileNotFoundError:
            continue
        with children:
            for entry in children:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if is_link(info):
                    continue
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    world += info.st_size
                    parts = path.relative_to(root).parts
                    if len(parts) == 1 and parts[0] in {
                        DATABASE_NAME, DATABASE_NAME + "-wal", DATABASE_NAME + "-shm",
                        DATABASE_NAME + "-journal",
                    }:
                        database += info.st_size
                    elif parts[0] == "assets" and path.suffix.casefold() in IMAGE_SUFFIXES:
                        originals += info.st_size
                    elif parts[:2] == (".lodandsy-cache", "maps-v1"):
                        map_cache += info.st_size
    archives, unreadable = [], 0
    for path in root.parent.glob("LODANDSY-before-*.lodbackup"):
        if stopped():
            break
        try:
            entry = inspect_backup(path, project_id, read_database, max_bytes, stopped)
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
            unreadable += 1
            continue
        if entry is not None:
            archives.append(entry)
    return StorageUsage(
        world, database, originals, map_cache,
        tuple(sorted(archives, key=lambda archive: archive.modified_ns, reverse=True)), unreadable,
    )
