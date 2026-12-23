import sqlite3
import threading
import traceback
from collections import Counter

import pytest

from project_mcp.db import _enable_wal, get_connection
from project_mcp.schema import CURRENT_SCHEMA_VERSION, REQUIRED_TABLES


def test_get_connection_creates_index_db_file(tmp_path):
    (tmp_path / ".project-mcp").mkdir()

    get_connection(tmp_path)

    assert (tmp_path / ".project-mcp" / "index.db").exists()


def test_get_connection_creates_project_mcp_dir_when_missing(tmp_path):
    get_connection(tmp_path)

    assert (tmp_path / ".project-mcp" / "index.db").exists()


@pytest.mark.parametrize(
    "linked",
    [
        ".project-mcp",
        ".project-mcp/index.db",
        ".project-mcp/index.db-wal",
        ".project-mcp/index.db-shm",
        ".project-mcp/index.db-journal",
    ],
)
@pytest.mark.parametrize("target", ["outside", "project/data"])
def test_get_connection_refuses_a_symlinked_index(tmp_path, linked, target):
    target_dir = tmp_path / target
    target_dir.mkdir(parents=True)
    victim = target_dir / "index.db"
    victim.touch()
    project = tmp_path / "project"
    link = project / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target_dir if linked == ".project-mcp" else victim)

    with pytest.raises(PermissionError, match="symlink"):
        get_connection(project)

    assert victim.read_bytes() == b""
    assert [path.name for path in target_dir.iterdir()] == ["index.db"]


def test_get_connection_reopening_preserves_data(tmp_path):
    (tmp_path / ".project-mcp").mkdir()

    conn = get_connection(tmp_path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()

    reopened = get_connection(tmp_path)
    rows = reopened.execute("SELECT x FROM t").fetchall()
    reopened.close()

    assert rows == [(1,)]


def test_get_connection_after_deleting_db_file_recreates_clean_db(tmp_path):
    (tmp_path / ".project-mcp").mkdir()

    conn = get_connection(tmp_path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()

    (tmp_path / ".project-mcp" / "index.db").unlink()

    recreated = get_connection(tmp_path)
    tables = {
        row[0]
        for row in recreated.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    recreated.close()

    assert "t" not in tables


def test_get_connection_auto_initializes_schema_tables(tmp_path):
    (tmp_path / ".project-mcp").mkdir()

    conn = get_connection(tmp_path)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    conn.close()

    assert REQUIRED_TABLES <= tables


def test_get_connection_invalidates_stale_schema_version(tmp_path):
    (tmp_path / ".project-mcp").mkdir()

    conn = get_connection(tmp_path)
    conn.execute(
        "INSERT INTO projects (root_path, created_at) VALUES ('/tmp/x', '2026-01-01')"
    )
    conn.execute("INSERT INTO files (project_id, path) VALUES (1, 'stale.py')")
    conn.execute("UPDATE index_metadata SET value = '0' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    reopened = get_connection(tmp_path)
    file_rows = reopened.execute("SELECT * FROM files").fetchall()
    version = reopened.execute(
        "SELECT value FROM index_metadata WHERE key = 'schema_version'"
    ).fetchone()
    reopened.close()

    assert file_rows == []
    assert version == (str(CURRENT_SCHEMA_VERSION),)


def test_get_connection_rebuilds_index_written_before_cross_module_edges(tmp_path):
    """Version 1 indexes lack cross-module calls and attribute references.

    Incremental refresh only re-indexes changed files, so without a rebuild an
    upgraded install would keep a partially old graph while reporting 'fresh'.
    """
    (tmp_path / ".project-mcp").mkdir()

    conn = get_connection(tmp_path)
    conn.execute(
        "INSERT INTO projects (root_path, created_at) VALUES ('/tmp/x', '2026-01-01')"
    )
    conn.execute("INSERT INTO files (project_id, path) VALUES (1, 'old.py')")
    conn.execute("UPDATE index_metadata SET value = '1' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    reopened = get_connection(tmp_path)
    file_rows = reopened.execute("SELECT * FROM files").fetchall()
    reopened.close()

    assert file_rows == []


def test_get_connection_waits_long_enough_for_a_concurrent_indexer(tmp_path):
    """A full re-index in another session can hold the write lock for many seconds."""
    conn = get_connection(tmp_path)
    timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.close()

    assert timeout_ms >= 30_000


def test_get_connection_reads_while_another_connection_holds_the_write_lock(tmp_path):
    """A second session re-indexing must not make status/read tools fail.

    Opening a connection on an already-initialised index used to write
    (schema_version INSERT OR IGNORE), so it queued behind the indexer's write
    lock and surfaced as "database is locked".
    """
    writer = get_connection(tmp_path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT OR REPLACE INTO index_metadata (key, value) VALUES ('index_status', 'indexing')"
    )

    reader = get_connection(tmp_path)
    try:
        rows = reader.execute(
            "SELECT value FROM index_metadata WHERE key = 'schema_version'"
        ).fetchall()
    finally:
        reader.close()
        writer.rollback()
        writer.close()

    assert rows == [(str(CURRENT_SCHEMA_VERSION),)]


def test_get_connection_puts_the_index_in_wal_mode(tmp_path):
    get_connection(tmp_path).close()

    conn = sqlite3.connect(tmp_path / ".project-mcp" / "index.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        conn.close()


def test_the_wal_switch_is_skipped_while_another_connection_recovers_the_index():
    class Recovering:
        """SQLite reports this lock only for an instant, so it is raised here."""

        def execute(self, sql):
            if "journal_mode" in sql:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY_RECOVERY
                raise error

    _enable_wal(Recovering())


def test_connections_opened_and_closed_at_the_same_time_are_never_reported_locked(tmp_path):
    get_connection(tmp_path).close()
    failures = []

    def open_and_close():
        for _ in range(150):
            try:
                get_connection(tmp_path).close()
            except sqlite3.OperationalError as error:
                where = traceback.extract_tb(error.__traceback__)[-1].name
                failures.append((error.sqlite_errorname, where))

    threads = [threading.Thread(target=open_and_close) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert Counter(failures) == {}


def test_get_connection_skips_the_wal_switch_while_another_connection_reads_and_keeps_its_timeout(tmp_path):
    get_connection(tmp_path).close()
    db_path = tmp_path / ".project-mcp" / "index.db"
    other = sqlite3.connect(db_path, isolation_level=None)
    other.execute("PRAGMA journal_mode=DELETE")
    other.execute("BEGIN")
    other.execute("SELECT * FROM index_metadata").fetchall()

    try:
        conn = get_connection(tmp_path)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.close()
    finally:
        other.execute("COMMIT")
        other.close()

    assert mode == "delete"
    assert timeout_ms >= 30_000
