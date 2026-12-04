"""Read-only SQLite access, WAL-safe database copying, and atomic file writes."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def open_readonly(db_path: Path, *, timeout: float = 5.0) -> sqlite3.Connection:
    """Open an existing SQLite database strictly read-only via URI mode=ro."""
    resolved = db_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database does not exist: {resolved}")
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


@contextmanager
def readonly_connection(db_path: Path, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a strictly read-only SQLite connection."""
    conn = open_readonly(db_path, timeout=timeout)
    try:
        yield conn
    finally:
        conn.close()


def check_integrity(db_path: Path, *, timeout: float = 5.0) -> tuple[bool, str]:
    """Run PRAGMA integrity_check on a SQLite database in read-only mode."""
    with readonly_connection(db_path, timeout=timeout) as conn:
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
    messages = [str(row[0]) for row in rows]
    if messages == ["ok"]:
        return True, "ok"
    return False, "; ".join(messages) if messages else "empty integrity_check result"


def backup_database(
    src_path: Path,
    dst_path: Path,
    *,
    verify_integrity: bool = True,
    timeout: float = 10.0,
) -> int:
    """WAL-safe SQLite copy using sqlite3.Connection.backup() + atomic os.replace().

    Opens src_path strictly read-only, writes into a temporary sibling file next to
    dst_path, optionally verifies integrity, and atomically replaces dst_path.
    Returns the final file size in bytes.
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=dst_path.parent,
        prefix=f".{dst_path.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with readonly_connection(src_path, timeout=timeout) as src_conn:
            dst_conn = sqlite3.connect(str(tmp_path), timeout=timeout)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()

        if verify_integrity:
            ok, msg = check_integrity(tmp_path, timeout=timeout)
            if not ok:
                raise sqlite3.DatabaseError(f"Backup integrity check failed for {src_path}: {msg}")

        size = tmp_path.stat().st_size
        os.replace(tmp_path, dst_path)
        return size
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_bytes(path: Path, data: bytes) -> int:
    """Atomically write bytes to path via a sibling temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        return len(data)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> int:
    """Atomically write UTF-8 text to path."""
    return atomic_write_bytes(path, text.encode(encoding))
