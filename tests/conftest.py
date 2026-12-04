"""Shared isolated tmp_path fixtures for agy-sync tests (never touches ~/.gemini)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from agy_sync.models import StoreKind, StorePaths
from agy_sync.protobuf import WIRE_LEN, WIRE_VARINT, WireField, encode_fields
from agy_sync.sync_engine import _FTS_SCHEMA_SQL, _SUMMARY_SCHEMA_SQL

CONV_DB_SCHEMA_SQL = """
CREATE TABLE trajectory_meta (
    trajectory_id   TEXT PRIMARY KEY,
    cascade_id      TEXT,
    trajectory_type INTEGER,
    source          INTEGER
);
CREATE TABLE trajectory_metadata_blob (
    id   TEXT DEFAULT "main" PRIMARY KEY,
    data BLOB
);
CREATE TABLE steps (
    idx               INTEGER PRIMARY KEY,
    step_type         INTEGER NOT NULL DEFAULT 0,
    status            INTEGER NOT NULL DEFAULT 0,
    has_subtrajectory NUMERIC NOT NULL DEFAULT false,
    metadata          BLOB,
    error_details     BLOB,
    permissions       BLOB,
    task_details      BLOB,
    render_info       BLOB,
    step_payload      BLOB,
    step_format       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE gen_metadata (
    idx  INTEGER PRIMARY KEY,
    data BLOB,
    size INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE executor_metadata (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);
CREATE TABLE parent_references (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);
CREATE TABLE battle_mode_infos (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);
"""


def snapshot_tree(root: Path) -> dict[str, str]:
    """Return {relative_posix_path: sha256_hex} for all regular files under root."""
    if not root.exists():
        return {}
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def make_trajectory_metadata_blob(
    *,
    root_cid: str,
    project_id: str,
    parent_cid: str = "",
    workspace_uris: tuple[str, ...] = (),
    nesting_depth: int = 0,
    extra_text: str = "",
) -> bytes:
    fields: list[WireField] = [
        WireField(6, WIRE_LEN, root_cid.encode("utf-8")),
        WireField(18, WIRE_LEN, project_id.encode("utf-8")),
    ]
    if parent_cid:
        fields.append(WireField(5, WIRE_LEN, parent_cid.encode("utf-8")))
    for uri in workspace_uris:
        fields.append(WireField(7, WIRE_LEN, uri.encode("utf-8")))
    if nesting_depth:
        fields.append(WireField(17, WIRE_VARINT, nesting_depth))
    if extra_text:
        inner = encode_fields([WireField(1, WIRE_LEN, extra_text.encode("utf-8"))])
        fields.append(WireField(8, WIRE_LEN, inner))
    return encode_fields(fields)


def make_raw_summary_blob(
    *,
    title: str,
    step_count: int,
    trajectory_id: str,
    meta_blob: bytes,
    source_enum: int | None = None,
    status_enum: int = 1,
) -> bytes:
    fields: list[WireField] = [
        WireField(1, WIRE_LEN, title.encode("utf-8")),
        WireField(2, WIRE_VARINT, step_count),
        WireField(4, WIRE_LEN, trajectory_id.encode("utf-8")),
        WireField(5, WIRE_VARINT, status_enum),
        WireField(15, WIRE_LEN, encode_fields([WireField(1, WIRE_LEN, title.encode("utf-8"))])),
        WireField(17, WIRE_LEN, meta_blob),
        WireField(22, WIRE_VARINT, 4),
        WireField(28, WIRE_VARINT, 4),
    ]
    if source_enum is not None:
        fields.append(WireField(20, WIRE_VARINT, source_enum))
    return encode_fields(fields)


def init_summary_db(store_dir: Path) -> Path:
    db_path = store_dir / "conversation_summaries.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_SUMMARY_SCHEMA_SQL)
        conn.executescript(_FTS_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    return db_path


def create_conv_db(
    store_dir: Path,
    *,
    cid: str,
    trajectory_id: str,
    source_int: int,
    meta_blob: bytes,
    steps: list[tuple[int, int, int, bytes | None, bytes | None, int]] | None = None,
    gen_metadata: list[tuple[int, bytes, int]] | None = None,
    executor_metadata: list[tuple[int, bytes]] | None = None,
    parent_references: list[tuple[int, bytes]] | None = None,
) -> Path:
    conv_dir = store_dir / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    db_path = conv_dir / f"{cid}.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(CONV_DB_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO trajectory_meta (trajectory_id, cascade_id, trajectory_type, source) "
            "VALUES (?, ?, 4, ?)",
            (trajectory_id, cid, source_int),
        )
        conn.execute(
            "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
            (meta_blob,),
        )
        for idx, step_type, status, metadata, payload, step_format in steps or []:
            conn.execute(
                "INSERT INTO steps (idx, step_type, status, metadata, step_payload, step_format) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (idx, step_type, status, metadata, payload, step_format),
            )
        for idx, data, size in gen_metadata or []:
            conn.execute(
                "INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)",
                (idx, data, size),
            )
        for idx, data in executor_metadata or []:
            conn.execute(
                "INSERT INTO executor_metadata (idx, data) VALUES (?, ?)",
                (idx, data),
            )
        for idx, data in parent_references or []:
            conn.execute(
                "INSERT INTO parent_references (idx, data) VALUES (?, ?)",
                (idx, data),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def insert_summary_row(
    store_dir: Path,
    *,
    cid: str,
    title: str,
    store: StoreKind,
    project_id: str,
    workspace_uris: list[str],
    step_count: int,
    last_modified_time: str = "2026-12-03 17:00:00.000000+00:00",
    parent_conversation_id: str = "",
    nesting_depth: int = 0,
    source_str: str = "",
    app_data_dir: str | None = None,
    raw_summary: bytes | None = None,
    preview: str = "",
    agent_name: str = "",
) -> None:
    db_path = init_summary_db(store_dir)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO conversation_summaries (
                conversation_id, title, preview, step_count, last_modified_time,
                workspace_uris, status, source, project_id, agent_name,
                parent_conversation_id, nesting_depth, battle_id, winning_conversation_id,
                not_fully_idle, killed, last_user_input_time, last_user_input_step_index,
                app_data_dir, raw_summary, group_id
            ) VALUES (?, ?, ?, ?, ?, ?, 'CASCADE_RUN_STATUS_IDLE', ?, ?, ?, ?, ?, '', '',
                      false, false, ?, 0, ?, ?, '')
            """,
            (
                cid,
                title,
                preview,
                step_count,
                last_modified_time,
                json.dumps(workspace_uris),
                source_str,
                project_id,
                agent_name,
                parent_conversation_id,
                nesting_depth,
                last_modified_time,
                store.app_data_dir if app_data_dir is None else app_data_dir,
                raw_summary,
            ),
        )
        if parent_conversation_id:
            conn.execute(
                "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) "
                "VALUES (?, ?)",
                (cid, parent_conversation_id),
            )
        conn.commit()
    finally:
        conn.close()


def write_project_json(config_dir: Path, filename: str, payload: dict[str, object]) -> Path:
    proj_dir = config_dir / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    path = proj_dir / filename
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


@pytest.fixture()
def isolated_paths(tmp_path: Path) -> StorePaths:
    """Create empty isolated CLI, Desktop, and config directories under tmp_path."""
    cli_dir = tmp_path / "antigravity-cli"
    app_dir = tmp_path / "antigravity"
    config_dir = tmp_path / "config"
    for d in (
        cli_dir / "conversations",
        app_dir / "conversations",
        config_dir / "projects",
    ):
        d.mkdir(parents=True, exist_ok=True)
    return StorePaths(
        cli_dir=cli_dir,
        app_dir=app_dir,
        config_dir=config_dir,
        state_file=tmp_path / "agy-sync" / "state.json",
        backup_dir=tmp_path / "agy-sync" / "backups",
    )
