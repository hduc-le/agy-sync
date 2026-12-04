"""Tests for read-only SQLite enforcement and WAL-safe database backups."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agy_sync.sqlite_io import (
    atomic_write_bytes,
    atomic_write_text,
    backup_database,
    check_integrity,
    readonly_connection,
)


def test_readonly_connection_blocks_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "sample.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'hello')")
    conn.commit()
    conn.close()

    with readonly_connection(db_path) as ro:
        assert ro.execute("SELECT val FROM items WHERE id = 1").fetchone()[0] == "hello"
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO items VALUES (2, 'forbidden')")


def test_wal_safe_backup_preserves_uncheckpointed_wal_frames(tmp_path: Path) -> None:
    src_db = tmp_path / "wal_source.db"
    dst_db = tmp_path / "wal_copy.db"

    writer = sqlite3.connect(str(src_db))
    writer.execute("PRAGMA journal_mode=WAL;")
    writer.execute("PRAGMA wal_autocheckpoint=0;")
    writer.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, payload TEXT)")
    writer.execute("INSERT INTO steps VALUES (0, 'initial-row')")
    writer.commit()

    reader = sqlite3.connect(str(src_db))
    reader.execute("BEGIN;")
    assert reader.execute("SELECT COUNT(*) FROM steps").fetchone()[0] == 1

    for i in range(1, 25):
        writer.execute("INSERT INTO steps VALUES (?, ?)", (i, f"wal-only-row-{i}"))
    writer.commit()

    wal_file = Path(f"{src_db}-wal")
    assert wal_file.is_file() and wal_file.stat().st_size > 0

    try:
        copied_bytes = backup_database(src_db, dst_db, verify_integrity=True)
        assert copied_bytes > 0
    finally:
        reader.close()
        writer.close()

    ok, msg = check_integrity(dst_db)
    assert ok is True
    assert msg == "ok"

    with readonly_connection(dst_db) as check_conn:
        rows = check_conn.execute("SELECT idx, payload FROM steps ORDER BY idx").fetchall()
    assert len(rows) == 25
    assert rows[0]["payload"] == "initial-row"
    assert rows[-1]["payload"] == "wal-only-row-24"


def test_atomic_write_helpers(tmp_path: Path) -> None:
    bin_path = tmp_path / "nested" / "data.bin"
    assert atomic_write_bytes(bin_path, b"\x00\x01\x02") == 3
    assert bin_path.read_bytes() == b"\x00\x01\x02"

    txt_path = tmp_path / "nested" / "note.txt"
    assert atomic_write_text(txt_path, "hello") == 5
    assert txt_path.read_text(encoding="utf-8") == "hello"
