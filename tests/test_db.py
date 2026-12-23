"""Schema migrations: a backup before every upgrade, and a database from a newer release is refused."""

import sqlite3

import pytest

from newsnest.db import (BACKUPS_KEPT, MIGRATIONS, BackupFailed, SchemaTooNew, _run_script, connect, migrate,
                         transaction)


def version(conn) -> int:
    return conn.execute("SELECT version FROM schema_version").fetchone()[0]


def schema(conn) -> list[str]:
    return sorted(r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))


def at_previous_version(env):
    """A database one release behind: all but the last migration applied, with a story in it.
    Built forward from the migrations, so it stays right whichever migration is added next."""
    conn = connect()
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with transaction(conn):
        for sql in MIGRATIONS[:-1]:
            _run_script(conn, sql)
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (len(MIGRATIONS) - 1,))
    conn.execute("INSERT INTO items (source_id, category, url, url_norm, title, fetched_at) "
                 "VALUES ('a', 'news', 'https://a.si/x', 'a.si/x', 'Kept', '2026-11-01T08:00:00+00:00')")
    return conn


def backups(env):
    return sorted((env.data / "backups").glob("*.db")) if (env.data / "backups").exists() else []


def older_backups(env, count=BACKUPS_KEPT):
    """Good copies from earlier upgrades, oldest first."""
    folder = env.data / "backups"
    folder.mkdir(exist_ok=True)
    files = [folder / f"newsnest-202601{day:02d}-120000-v9.db" for day in range(1, count + 1)]
    for file in files:
        copy = sqlite3.connect(file)
        copy.execute("CREATE TABLE t (x)")
        copy.commit()
        copy.close()
    return files


class FullDisk:
    """A connection whose VACUUM INTO writes half a file and then runs out of space, as SQLite does."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, *args):
        if not sql.startswith("VACUUM INTO"):
            return self.conn.execute(sql, *args)
        [[target]] = args
        for name in (target, target + "-journal"):
            with open(name, "wb") as f:
                f.write(bytes(5000))
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error


def test_a_fresh_install_takes_no_backup(env):
    conn = connect()
    migrate(conn)
    migrate(conn)  # a restart with nothing pending
    assert backups(env) == []
    conn.close()


def test_an_upgrade_backs_up_the_database_as_it_was(env):
    conn = at_previous_version(env)
    before = schema(conn)
    assert migrate(conn) == len(MIGRATIONS)
    assert version(conn) == len(MIGRATIONS)
    [backup] = backups(env)
    assert backup.name.endswith(f"-v{len(MIGRATIONS) - 1}.db")
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT version FROM schema_version").fetchone()[0] == len(MIGRATIONS) - 1
    assert copy.execute("SELECT title FROM items").fetchall() == [("Kept",)]
    assert schema(copy) == before != schema(conn)  # the layout before the upgrade, not after
    copy.close()
    migrate(conn)  # nothing pending now: no second copy
    assert len(backups(env)) == 1
    conn.close()


def test_only_the_newest_backups_are_kept(env):
    folder = env.data / "backups"
    older_backups(env, BACKUPS_KEPT + 1)
    (folder / "mine.db").write_bytes(b"")  # not ours: left alone
    conn = at_previous_version(env)
    migrate(conn)
    kept = [p.name for p in backups(env) if p.name != "mine.db"]
    assert len(kept) == BACKUPS_KEPT
    assert kept[-1].endswith(f"-v{len(MIGRATIONS) - 1}.db")  # the new one survives
    assert "newsnest-20260101-120000-v9.db" not in kept  # the oldest went
    assert (folder / "mine.db").exists()
    conn.close()


def test_a_failed_backup_stops_the_upgrade(env):
    conn = at_previous_version(env)
    (env.data / "backups").write_text("a file where the folder should be")
    with pytest.raises(OSError):
        migrate(conn)
    assert version(conn) == len(MIGRATIONS) - 1
    conn.close()


def test_a_full_disk_says_so_and_leaves_nothing_behind(env):
    conn = at_previous_version(env)
    good = older_backups(env)
    for _ in range(3):  # Docker restarting the app
        with pytest.raises(BackupFailed, match="Not enough disk space.*The database was not changed"):
            migrate(FullDisk(conn))
    assert sorted((env.data / "backups").iterdir()) == good
    assert version(conn) == len(MIGRATIONS) - 1
    assert migrate(conn) == len(MIGRATIONS)  # space was freed
    kept = backups(env)
    assert kept[:-1] == good[1:] and kept[-1].name.endswith(f"-v{len(MIGRATIONS) - 1}.db")
    conn.close()


def test_a_backup_cut_off_by_sqlite_leaves_nothing_behind(env):
    """The real thing: SQLite hits a file size limit while it writes the copy."""
    resource = pytest.importorskip("resource")
    conn = at_previous_version(env)
    conn.execute("UPDATE items SET snippet = ?", ("x" * 1_000_000,))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (500_000, limits[1]))
    try:
        with pytest.raises(sqlite3.OperationalError):
            migrate(conn)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert list((env.data / "backups").iterdir()) == []
    assert version(conn) == len(MIGRATIONS) - 1
    conn.close()


def test_broken_backups_do_not_push_out_good_ones(env):
    """What failed backups left behind up to 0.9.1, newer than the good copies."""
    good = older_backups(env)
    folder = env.data / "backups"
    whole = good[0].read_bytes()
    (folder / "newsnest-20260201-120000-v9.db").write_bytes(b"")
    (folder / "newsnest-20260202-120000-v9.db").write_bytes(bytes(5000))  # the header is written last
    (folder / "newsnest-20260203-120000-v9.db").write_bytes(whole[:-1])
    (folder / "newsnest-20260204-120000-v9.db").write_bytes(whole)
    (folder / "newsnest-20260204-120000-v9.db-journal").write_bytes(b"x")
    (folder / "newsnest-20260205-120000-v9.db-journal").write_bytes(b"x")  # its .db is already gone
    (folder / "newsnest-20260206-120000-v9.db.partial").write_bytes(whole)  # killed halfway
    (folder / "newsnest-20260206-120000-v9.db.partial-journal").write_bytes(b"x")
    conn = at_previous_version(env)
    migrate(conn)
    left = sorted(folder.iterdir())
    assert left[:-1] == good[1:] and left[-1].name.endswith(f"-v{len(MIGRATIONS) - 1}.db")
    conn.close()


def test_a_database_from_a_newer_release_is_refused(env):
    conn = connect()
    migrate(conn)
    conn.execute("UPDATE schema_version SET version = ?", (len(MIGRATIONS) + 1,))
    with pytest.raises(SchemaTooNew, match=f"version {len(MIGRATIONS) + 1}.*up to {len(MIGRATIONS)}"):
        migrate(conn)
    assert version(conn) == len(MIGRATIONS) + 1  # untouched
    assert backups(env) == []
    conn.close()


def test_the_app_will_not_start_on_a_newer_database(env, monkeypatch):
    from fastapi.testclient import TestClient

    from newsnest.web import app
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    conn = connect()
    migrate(conn)
    conn.execute("UPDATE schema_version SET version = ?", (len(MIGRATIONS) + 1,))
    conn.close()
    with pytest.raises(SchemaTooNew):
        with TestClient(app):
            pass


def test_an_in_memory_database_upgrades_without_a_backup():
    from newsnest.db import _run_script, transaction
    conn = connect(":memory:")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with transaction(conn):
        _run_script(conn, MIGRATIONS[0])
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    assert migrate(conn) == len(MIGRATIONS)
    assert version(conn) == len(MIGRATIONS)
    conn.close()
