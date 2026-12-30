"""Everything in one file: the owner's backup when NewsNest has more than one user.

The zip has the same folders as the server (config/ and data/), so restoring is unpacking it. AI keys and logins are
left out; it does hold everyone's reading and the password hashes.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from newsnest import accounts
from newsnest.bootstrap import env_folder

_running = threading.Lock()
PREFIX = ".export-"
_SKIP = (".bak", ".tmp")


class ExportError(Exception):
    pass


def everything() -> Path:
    """Writes the zip into a folder of its own next to the databases; the caller deletes that folder afterwards."""
    if not _running.acquire(blocking=False):
        raise ExportError("a backup is already being made; try again in a minute")
    try:
        return _everything()
    finally:
        _running.release()


def _everything() -> Path:
    data, config = env_folder("DATA_DIR"), env_folder("CONFIG_DIR")
    for left in data.glob(PREFIX + "*"):   # an earlier download the app was stopped in
        if time.time() - left.stat().st_mtime > 3600:   # a newer one may still be on its way to someone
            shutil.rmtree(left, ignore_errors=True)
    databases = [data / "newsnest.db", *sorted(data.glob("users/*/newsnest.db"))]
    size = sum(f.stat().st_size for f in databases if f.exists())
    if shutil.disk_usage(data).free < size * 2:   # the zip, and a copy of one database at a time
        raise ExportError(f"not enough disk space: it needs up to {size * 2 / 1e6:.0f} MB")
    folder = Path(tempfile.mkdtemp(prefix=PREFIX, dir=data))
    try:
        missing = []
        target = folder / "newsnest-backup.zip"
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
            for file in databases:
                name = f"data/{file.relative_to(data).as_posix()}"
                if not _add_database(out, file, name, folder / "copy.db"):
                    missing.append(name)
            if not _add_database(out, accounts.path(), "data/accounts.db", folder / "copy.db", _without_secrets):
                missing.append("data/accounts.db")
            for file in sorted(config.rglob("*")):
                if file.is_file() and not file.is_symlink() and file.suffix not in _SKIP:
                    out.write(file, f"config/{file.relative_to(config).as_posix()}")
            if missing:
                out.writestr("NOT-IN-THIS-BACKUP.txt", "These files could not be read:\n" + "\n".join(missing) + "\n")
        return target
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _add_database(out: zipfile.ZipFile, file: Path, name: str, copy: Path, change=None) -> bool:
    """A consistent copy, safe while others write. False when the file can't be read: the rest is still worth having."""
    if not file.exists():
        return True
    copy.unlink(missing_ok=True)
    try:
        source, dest = sqlite3.connect(file, timeout=10), sqlite3.connect(copy)
        try:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")   # one file, no -wal beside it
            if change:
                change(dest)
        finally:
            source.close()
            dest.close()
        out.write(copy, name)
        return True
    except sqlite3.Error:
        return False
    finally:
        copy.unlink(missing_ok=True)


def _without_secrets(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM ai_keys")
    conn.execute("DELETE FROM sessions")
    conn.commit()
    conn.execute("VACUUM")   # deleted rows would stay readable in the file
