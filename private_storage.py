"""Unix storage primitives for project owners. No implicit migrations or secrets."""
from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def outside_git(path: Path) -> Path:
    """Reject worktrees (including .git files), symlinks and bare repositories."""
    path = path.expanduser().absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or part.name in {".git", ".."} or os.path.lexists(part / ".git"):
            raise ValueError("private storage requires a physical path outside Git")
        if (part / "HEAD").is_file() and (part / "objects").is_dir() and (part / "refs").is_dir():
            raise ValueError("bare Git repository")
    return path


def private_dir(directory: Path) -> Path:
    """Create missing parents owner-only. Never chmod a caller's existing shared directory."""
    directory = outside_git(directory)
    if directory in (Path.home(), Path(directory.anchor)):
        raise ValueError("a dedicated directory is required")
    pending = []
    current = directory
    while not current.exists():
        pending.append(current)
        current = current.parent
    for new in reversed(pending):
        new.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError("expected an owned 0700 directory")
    return directory


def private_file(path: Path) -> Path:
    path = outside_git(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise PermissionError("expected an owned 0600 file")
    return path


def _ready(path: Path) -> None:
    private_file(path)
    private_dir(path.parent)
    for ext in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + ext)
        if os.path.lexists(sidecar):
            private_file(sidecar)


def verify(conn: sqlite3.Connection) -> None:
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("database integrity failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("foreign key violation")


def _layout(conn: sqlite3.Connection) -> tuple:
    return (
        conn.execute("PRAGMA application_id").fetchone(),
        conn.execute("PRAGMA user_version").fetchone(),
        conn.execute("PRAGMA page_count").fetchone(),
        conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name").fetchall(),
    )


def sync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup(database: Path, folder: Path) -> Path:
    """Back up committed state (including WAL), verify on reopen and publish without replacement."""
    database = outside_git(database)
    _ready(database)
    folder = private_dir(folder)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        target = Path(temp) / "snapshot.sqlite"
        target.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as src:
            src.execute("BEGIN")
            original = _layout(src)
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as check:
            verify(check)
            if _layout(check) != original:
                raise ValueError("backup readback mismatch")
        with target.open("rb") as file:
            os.fsync(file.fileno())
        result = folder / f"{database.stem}-{stamp}.sqlite"
        os.link(target, result)
        sync_dir(folder)
    return private_file(result)


def prepare_database(path: Path) -> Path:
    """Reserve a private database without following links or chmodding arbitrary targets."""
    path = outside_git(path)
    private_dir(path.parent)
    for ext in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + ext)
        if os.path.lexists(sidecar):
            private_file(sidecar)
            if not path.exists():
                raise ValueError("orphaned database sidecar")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    return private_file(path)


def backup_current(db: sqlite3.Connection) -> Path | None:
    """Called under BEGIN IMMEDIATE before changing a persisted schema."""
    if not db.in_transaction:
        raise RuntimeError("take the writer lock before backup")
    filename = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
    if filename and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        path = Path(filename)
        return backup(path, path.parent / "backups")
    return None


def sql_script(db: sqlite3.Connection, script: str) -> None:
    """Execute trusted schema statements, including triggers, without implicit commits."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("incomplete schema")




def write_private(path: Path, payload: bytes, *, replace: bool = False) -> None:
    """Atomic derived exports, with no silent replacement of original media."""
    path = outside_git(path)
    private_dir(path.parent)
    if os.path.lexists(path):
        private_file(path)
        if not replace:
            if path.read_bytes() != payload:
                raise ValueError("conflicting media content")
            return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            if replace:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    sync_dir(path.parent)
    private_file(path)
