"""Read-only sync planner and WAL-safe, atomic bidirectional sync executor."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from agy_sync.discovery import (
    StoreDiscovery,
    build_session_trees,
    detect_daemons,
    discover_projects,
    discover_store_sessions,
    file_uri_to_path,
    resolve_desktop_project,
)
from agy_sync.mapper import (
    SyncLedger,
    build_reverse_mirror_map,
    build_tree_replacements,
    classify_tree,
    map_cid,
    resolve_tree_id_map,
)
from agy_sync.models import (
    ActionKind,
    ActionOutcome,
    DaemonInfo,
    Direction,
    ProjectInfo,
    SessionSummary,
    SessionTree,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncProgress,
    SyncResult,
)
from agy_sync.protobuf import (
    ProtobufDecodeError,
    build_checkpoint_title_payload,
    has_checkpoint_title,
    rewrite_bytes,
    transform_raw_summary,
    transform_trajectory_metadata,
    update_proto_cache,
)
from agy_sync.sqlite_io import atomic_write_text, backup_database, readonly_connection

_SUMMARY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversation_summaries (
    conversation_id            TEXT PRIMARY KEY,
    title                      TEXT NOT NULL DEFAULT "",
    preview                    TEXT NOT NULL DEFAULT "",
    step_count                 INTEGER NOT NULL DEFAULT 0,
    last_modified_time         DATETIME NOT NULL,
    workspace_uris             TEXT NOT NULL,
    status                     TEXT NOT NULL DEFAULT "",
    source                     TEXT NOT NULL DEFAULT "",
    project_id                 TEXT NOT NULL DEFAULT "",
    agent_name                 TEXT NOT NULL DEFAULT "",
    parent_conversation_id     TEXT NOT NULL DEFAULT "",
    nesting_depth              INTEGER NOT NULL DEFAULT 0,
    battle_id                  TEXT NOT NULL DEFAULT "",
    winning_conversation_id    TEXT NOT NULL DEFAULT "",
    not_fully_idle             NUMERIC NOT NULL DEFAULT false,
    killed                     NUMERIC NOT NULL DEFAULT false,
    last_user_input_time       DATETIME NOT NULL,
    last_user_input_step_index INTEGER NOT NULL DEFAULT -1,
    app_data_dir               TEXT NOT NULL DEFAULT "",
    raw_summary                BLOB,
    group_id                   TEXT NOT NULL DEFAULT ""
);
CREATE INDEX IF NOT EXISTS idx_conversation_summaries_last_modified_time
    ON conversation_summaries(last_modified_time);
CREATE INDEX IF NOT EXISTS idx_conversation_summaries_last_user_input_time
    ON conversation_summaries(last_user_input_time);
CREATE TABLE IF NOT EXISTS conversation_parents (
    conversation_id TEXT PRIMARY KEY,
    parent_id       TEXT NOT NULL
) WITHOUT ROWID;
"""

_FTS_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS conversations_fts USING fts5(
    conversation_id UNINDEXED,
    chunk_index UNINDEXED,
    chunk_first_step UNINDEXED,
    chunk_last_step UNINDEXED,
    last_modified_time UNINDEXED,
    step_count UNINDEXED,
    last_step_created_at UNINDEXED,
    archived UNINDEXED,
    user_step_byte_offsets UNINDEXED,
    agent_step_byte_offsets UNINDEXED,
    title,
    workspace,
    project,
    user_body,
    agent_body,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '1 2 3'
);
"""


def _resolve_target_project(
    *,
    single_dir: Direction,
    root: SessionSummary,
    target_cid: str,
    is_back_sync: bool,
    dst_sessions: Mapping[str, SessionSummary],
    projects: list[ProjectInfo],
    project_override: str | None,
) -> tuple[str, str, str, bool]:
    """Resolve (project_id, project_name, folder_uri, emit_outside_warning)."""
    if single_dir is not Direction.CLI_TO_DESKTOP:
        return "default-cli-project", "CLI Project", "", False

    if project_override is not None:
        pid, pname, uri = resolve_desktop_project(
            root.workspace_uris,
            projects,
            override=project_override,
        )
        return pid, pname, uri, pid == "outside-of-project"

    if is_back_sync:
        existing_origin = dst_sessions.get(target_cid)
        if (
            existing_origin is not None
            and existing_origin.project_id
            and existing_origin.project_id != "default-cli-project"
        ):
            matched = next(
                (p for p in projects if p.project_id == existing_origin.project_id),
                None,
            )
            if matched is not None:
                return matched.project_id, matched.name, matched.folder_uri, False
            fallback_uri = (
                existing_origin.workspace_uris[0] if existing_origin.workspace_uris else ""
            )
            return existing_origin.project_id, existing_origin.project_id, fallback_uri, False

    pid, pname, uri = resolve_desktop_project(
        root.workspace_uris,
        projects,
        override=None,
    )
    return pid, pname, uri, pid == "outside-of-project"


def _matches_session_filter(session_id: str, session_ids: set[str] | None) -> bool:
    """Match a full UUID or unambiguous prefix against user-supplied session filters."""
    if session_ids is None:
        return True
    if session_id in session_ids:
        return True
    sid_lower = session_id.lower()
    return any(
        bool(token) and sid_lower.startswith(token.strip().lower())
        for token in session_ids
    )


def _allocate_clone_id_map(tree: SessionTree, used_cids: set[str]) -> dict[str, str]:
    """Allocate fresh, collision-free UUIDv4 identifiers for every node in a SessionTree."""
    id_map: dict[str, str] = {}
    for session in tree.all_sessions():
        new_cid = str(uuid.uuid4())
        while new_cid in used_cids:
            new_cid = str(uuid.uuid4())
        used_cids.add(new_cid)
        id_map[session.session_id] = new_cid
    return id_map


def _plan_single_direction(
    *,
    single_dir: Direction,
    src_discovery: StoreDiscovery,
    dst_discovery: StoreDiscovery,
    projects: list[ProjectInfo],
    ledger: SyncLedger,
    extra_dst_cids: set[str],
    handled_src_cids: set[str],
    conflicted_src_cids: set[str],
    session_ids: set[str] | None,
    project_override: str | None,
    force: bool,
    as_new: bool = False,
) -> tuple[list[SyncAction], set[str], set[str]]:
    src_store = single_dir.source_store
    dst_store = single_dir.target_store

    all_dst_cids = set(dst_discovery.sessions.keys()) | extra_dst_cids
    used_clone_cids = set(src_discovery.sessions.keys()) | all_dst_cids
    reverse_mirrors = build_reverse_mirror_map(all_dst_cids, single_dir)

    trees = build_session_trees(src_discovery)
    actions: list[SyncAction] = []
    planned_target_cids: set[str] = set()
    conflicted_target_cids: set[str] = set()

    for tree in trees:
        root = tree.root
        if not _matches_session_filter(root.session_id, session_ids):
            continue

        if as_new:
            id_map = _allocate_clone_id_map(tree, used_clone_cids)
            is_back_sync = False
            is_clone = True
            target_cid = id_map[root.session_id]
            kind = ActionKind.CREATE
            reason = "clone as new standalone session"
            warnings: tuple[str, ...] = ()
        else:
            id_map, is_back_sync = resolve_tree_id_map(
                tree,
                single_dir,
                reverse_mirrors=reverse_mirrors,
                ledger=ledger,
            )
            is_clone = False
            target_cid = id_map[root.session_id]

            if root.session_id in handled_src_cids:
                kind = ActionKind.SKIP
                reason = f"already planned in {single_dir.reversed.value} in this run"
                warnings = ()
            elif root.session_id in conflicted_src_cids:
                kind = ActionKind.SKIP
                reason = f"conflict already reported in {single_dir.reversed.value} for this pair"
                warnings = ()
            else:
                kind, reason, warnings = classify_tree(
                    tree,
                    single_dir,
                    dst_sessions=dst_discovery.sessions,
                    reverse_mirrors=reverse_mirrors,
                    ledger=ledger,
                    id_map=id_map,
                    force=force,
                )

        target_project_id, target_project_name, target_folder_uri, warn_outside = (
            _resolve_target_project(
                single_dir=single_dir,
                root=root,
                target_cid=target_cid,
                is_back_sync=is_back_sync,
                dst_sessions=dst_discovery.sessions,
                projects=projects,
                project_override=project_override,
            )
        )
        if warn_outside and kind in (ActionKind.CREATE, ActionKind.UPDATE):
            warnings = (*warnings, "no matching Desktop project; assigning outside-of-project")

        if kind in (ActionKind.CREATE, ActionKind.UPDATE):
            planned_target_cids.update(id_map.values())
        elif kind is ActionKind.CONFLICT:
            conflicted_target_cids.update(id_map.values())

        actions.append(
            SyncAction(
                kind=kind,
                direction=single_dir,
                source_store=src_store,
                target_store=dst_store,
                source_session_id=root.session_id,
                target_session_id=target_cid,
                title=root.title or root.preview[:60] or root.session_id,
                reason=reason,
                source_tree=tree,
                id_map=id_map,
                target_project_id=target_project_id,
                target_project_name=target_project_name,
                target_folder_uri=target_folder_uri,
                warnings=warnings,
                is_back_sync=is_back_sync,
                is_clone=is_clone,
            )
        )

    for legacy_cid in src_discovery.legacy_pb_ids:
        if not _matches_session_filter(legacy_cid, session_ids):
            continue
        placeholder = SessionSummary(
            session_id=legacy_cid,
            store=src_store,
            title=legacy_cid,
            project_id="",
            workspace_uris=(),
            source=src_store.trajectory_source_int,
            step_count=0,
            last_modified_ms=0,
            created_ms=0,
            app_data_dir=src_store.app_data_dir,
        )
        actions.append(
            SyncAction(
                kind=ActionKind.SKIP,
                direction=single_dir,
                source_store=src_store,
                target_store=dst_store,
                source_session_id=legacy_cid,
                target_session_id=map_cid(legacy_cid, single_dir),
                title=legacy_cid,
                reason="unsupported_legacy_pb: legacy .pb file is skipped",
                source_tree=SessionTree(root=placeholder),
                id_map={},
            )
        )

    return actions, planned_target_cids, conflicted_target_cids


def build_sync_plan(
    paths: StorePaths,
    direction: Direction = Direction.BIDIRECTIONAL,
    *,
    session_ids: set[str] | None = None,
    project_override: str | None = None,
    force: bool = False,
    as_new: bool = False,
) -> SyncPlan:
    """Compute a complete, strictly read-only SyncPlan with zero filesystem writes."""
    if as_new:
        if direction is Direction.BIDIRECTIONAL:
            raise ValueError(
                "--as-new requires a single direction "
                "(--direction cli-to-desktop or --direction desktop-to-cli)"
            )
        if not session_ids:
            raise ValueError(
                "--as-new requires at least one --session <uuid> to prevent bulk duplication"
            )

    projects = discover_projects(paths.config_dir)
    cli_discovery = discover_store_sessions(paths.cli_dir, StoreKind.CLI)
    desktop_discovery = discover_store_sessions(paths.app_dir, StoreKind.DESKTOP)
    daemon_status = detect_daemons(paths)
    ledger = SyncLedger.load(paths.resolved_state_file())

    actions: list[SyncAction] = []
    warnings: list[str] = []

    if direction is Direction.CLI_TO_DESKTOP:
        dir_actions, _, _ = _plan_single_direction(
            single_dir=Direction.CLI_TO_DESKTOP,
            src_discovery=cli_discovery,
            dst_discovery=desktop_discovery,
            projects=projects,
            ledger=ledger,
            extra_dst_cids=set(),
            handled_src_cids=set(),
            conflicted_src_cids=set(),
            session_ids=session_ids,
            project_override=project_override,
            force=force,
            as_new=as_new,
        )
        actions.extend(dir_actions)
    elif direction is Direction.DESKTOP_TO_CLI:
        dir_actions, _, _ = _plan_single_direction(
            single_dir=Direction.DESKTOP_TO_CLI,
            src_discovery=desktop_discovery,
            dst_discovery=cli_discovery,
            projects=projects,
            ledger=ledger,
            extra_dst_cids=set(),
            handled_src_cids=set(),
            conflicted_src_cids=set(),
            session_ids=session_ids,
            project_override=None,
            force=force,
            as_new=as_new,
        )
        actions.extend(dir_actions)
    else:
        c2d_actions, planned_desktop_cids, conflicted_desktop_cids = _plan_single_direction(
            single_dir=Direction.CLI_TO_DESKTOP,
            src_discovery=cli_discovery,
            dst_discovery=desktop_discovery,
            projects=projects,
            ledger=ledger,
            extra_dst_cids=set(),
            handled_src_cids=set(),
            conflicted_src_cids=set(),
            session_ids=session_ids,
            project_override=project_override,
            force=force,
        )
        d2c_actions, _, _ = _plan_single_direction(
            single_dir=Direction.DESKTOP_TO_CLI,
            src_discovery=desktop_discovery,
            dst_discovery=cli_discovery,
            projects=projects,
            ledger=ledger,
            extra_dst_cids=planned_desktop_cids,
            handled_src_cids=planned_desktop_cids,
            conflicted_src_cids=conflicted_desktop_cids,
            session_ids=session_ids,
            project_override=None,
            force=force,
        )
        actions.extend(c2d_actions)
        actions.extend(d2c_actions)

    if daemon_status.desktop_running and any(
        a.needs_write and a.target_store is StoreKind.DESKTOP for a in actions
    ):
        warnings.append(
            "Desktop daemon is running; direct writes will be blocked unless --live-rpc is used"
        )
    if daemon_status.cli_running and any(
        a.needs_write and a.target_store is StoreKind.CLI for a in actions
    ):
        warnings.append(
            "CLI daemon is running; direct writes will be blocked unless --allow-live is used"
        )

    return SyncPlan(
        direction=direction,
        paths=paths,
        daemon_status=daemon_status,
        actions=tuple(actions),
        warnings=tuple(warnings),
    )


def _rewrite_blob_safe(blob: bytes | None, replacements: Mapping[bytes, bytes]) -> bytes | None:
    if not blob:
        return blob
    try:
        rewritten, _ = rewrite_bytes(blob, replacements)
        return rewritten
    except ProtobufDecodeError:
        return blob


def _backup_and_transform_conv_db(
    *,
    src_db_path: Path,
    dst_db_path: Path,
    dst_cid: str,
    target_store: StoreKind,
    id_map: Mapping[str, str],
    target_project_id: str,
    target_folder_uri: str,
    replacements: Mapping[bytes, bytes],
    ensure_title: str | None,
    clone_trajectory_id: bool = False,
) -> tuple[int, dict[bytes, bytes]]:
    """WAL-safe backup + in-temp transform + integrity check + atomic os.replace."""
    dst_db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=dst_db_path.parent,
        prefix=f".{dst_cid}.db.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    effective_replacements: dict[bytes, bytes] = dict(replacements)

    try:
        with readonly_connection(src_db_path, timeout=10.0) as src_conn:
            dst_conn = sqlite3.connect(str(tmp_path), timeout=10.0)
            try:
                src_conn.backup(dst_conn)
                tables = {
                    str(r[0])
                    for r in dst_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }

                if "trajectory_meta" in tables:
                    if clone_trajectory_id:
                        rows = dst_conn.execute(
                            "SELECT rowid, trajectory_id FROM trajectory_meta"
                        ).fetchall()
                        for rowid, old_tid in rows:
                            new_tid = str(uuid.uuid4())
                            if isinstance(old_tid, str) and old_tid:
                                effective_replacements[old_tid.encode("utf-8")] = new_tid.encode(
                                    "utf-8"
                                )
                            dst_conn.execute(
                                "UPDATE trajectory_meta SET trajectory_id = ?, cascade_id = ?, "
                                "source = ?, trajectory_type = COALESCE(trajectory_type, 4) "
                                "WHERE rowid = ?",
                                (new_tid, dst_cid, target_store.trajectory_source_int, rowid),
                            )
                    else:
                        dst_conn.execute(
                            "UPDATE trajectory_meta SET cascade_id = ?, source = ?, "
                            "trajectory_type = COALESCE(trajectory_type, 4)",
                            (dst_cid, target_store.trajectory_source_int),
                        )

                if "trajectory_metadata_blob" in tables:
                    rows = dst_conn.execute(
                        "SELECT id, data FROM trajectory_metadata_blob"
                    ).fetchall()
                    for row_id, data in rows:
                        blob = bytes(data) if isinstance(data, (bytes, bytearray)) else b""
                        new_blob = transform_trajectory_metadata(
                            blob,
                            id_map=id_map,
                            target_project_id=target_project_id,
                            target_folder_uri=target_folder_uri,
                            replacements=effective_replacements,
                        )
                        dst_conn.execute(
                            "UPDATE trajectory_metadata_blob SET data = ? WHERE id = ?",
                            (new_blob, row_id),
                        )

                if "steps" in tables:
                    step_cols = {
                        str(r[1]) for r in dst_conn.execute("PRAGMA table_info(steps)").fetchall()
                    }
                    has_format = "step_format" in step_cols
                    blob_cols = [
                        c
                        for c in (
                            "metadata",
                            "error_details",
                            "permissions",
                            "task_details",
                            "render_info",
                            "step_payload",
                        )
                        if c in step_cols
                    ]
                    if blob_cols:
                        select_cols = ["idx", *blob_cols]
                        if has_format:
                            select_cols.append("step_format")
                        rows = dst_conn.execute(
                            f"SELECT {', '.join(select_cols)} FROM steps"
                        ).fetchall()
                        for row in rows:
                            idx = row[0]
                            step_format = int(row[-1]) if has_format and row[-1] is not None else 0
                            updates: dict[str, bytes] = {}
                            for col_i, col in enumerate(blob_cols, start=1):
                                raw_val = row[col_i]
                                if not isinstance(raw_val, (bytes, bytearray)) or not raw_val:
                                    continue
                                if col == "step_payload" and step_format != 0:
                                    continue
                                orig_b = bytes(raw_val)
                                new_b = _rewrite_blob_safe(orig_b, effective_replacements)
                                if new_b is not None and new_b != orig_b:
                                    updates[col] = new_b
                            if updates:
                                set_clause = ", ".join(f"{c} = ?" for c in updates)
                                dst_conn.execute(
                                    f"UPDATE steps SET {set_clause} WHERE idx = ?",
                                    (*updates.values(), idx),
                                )

                    if ensure_title and "step_type" in step_cols and "step_payload" in step_cols:
                        ckpt_rows = dst_conn.execute(
                            "SELECT step_payload FROM steps "
                            "WHERE idx < 50 AND step_type = 23 AND status = 3"
                        ).fetchall()
                        already_titled = any(
                            has_checkpoint_title(bytes(r[0]))
                            for r in ckpt_rows
                            if isinstance(r[0], (bytes, bytearray))
                        )
                        if not already_titled:
                            max_row = dst_conn.execute(
                                "SELECT COALESCE(MAX(idx), -1) FROM steps"
                            ).fetchone()
                            next_idx = (int(max_row[0]) if max_row else -1) + 1
                            payload = build_checkpoint_title_payload(ensure_title)
                            if has_format:
                                dst_conn.execute(
                                    "INSERT INTO steps "
                                    "(idx, step_type, status, step_payload, step_format) "
                                    "VALUES (?, 23, 3, ?, 0)",
                                    (next_idx, payload),
                                )
                            else:
                                dst_conn.execute(
                                    "INSERT INTO steps (idx, step_type, status, step_payload) "
                                    "VALUES (?, 23, 3, ?)",
                                    (next_idx, payload),
                                )

                for tbl in (
                    "gen_metadata",
                    "executor_metadata",
                    "parent_references",
                    "battle_mode_infos",
                ):
                    if tbl not in tables:
                        continue
                    rows = dst_conn.execute(f"SELECT idx, data FROM {tbl}").fetchall()
                    for idx, data in rows:
                        if not isinstance(data, (bytes, bytearray)) or not data:
                            continue
                        orig_b = bytes(data)
                        new_b = _rewrite_blob_safe(orig_b, effective_replacements)
                        if new_b is not None and new_b != orig_b:
                            dst_conn.execute(
                                f"UPDATE {tbl} SET data = ? WHERE idx = ?",
                                (new_b, idx),
                            )

                dst_conn.commit()
                check = dst_conn.execute("PRAGMA integrity_check;").fetchone()
                if not check or str(check[0]) != "ok":
                    raise sqlite3.DatabaseError(f"Integrity check failed for {dst_cid}: {check}")
            finally:
                dst_conn.close()

        size = tmp_path.stat().st_size
        os.replace(tmp_path, dst_db_path)
        return size, effective_replacements
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _apply_text_replacements(content: str, replacements: Mapping[bytes, bytes]) -> str:
    if not content or not replacements:
        return content
    ordered = sorted(
        (
            (k.decode("utf-8", errors="ignore"), v.decode("utf-8", errors="ignore"))
            for k, v in replacements.items()
        ),
        key=lambda kv: len(kv[0]),
        reverse=True,
    )
    for old_s, new_s in ordered:
        if old_s and old_s in content:
            content = content.replace(old_s, new_s)
    return content


def _rewrite_swarm_file(
    rel_path: Path,
    src_file: Path,
    dst_file: Path,
    id_map: Mapping[str, str],
    replacements: Mapping[bytes, bytes],
) -> int | None:
    """Rewrite UUIDs in .system_generated/swarm/{swarm.json,members.json,board.jsonl}.

    Returns bytes written if handled, or None to fall back to verbatim copy.
    """
    posix_rel = rel_path.as_posix()
    if posix_rel == ".system_generated/swarm/swarm.json":
        try:
            data = json.loads(src_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        swarm_id = data.get("swarm_id")
        if isinstance(swarm_id, str) and swarm_id in id_map:
            data["swarm_id"] = id_map[swarm_id]
        return atomic_write_text(dst_file, json.dumps(data, indent=2) + "\n")

    if posix_rel == ".system_generated/swarm/members.json":
        try:
            data = json.loads(src_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        members = data.get("members")
        if isinstance(members, dict):
            for info in members.values():
                if isinstance(info, dict):
                    cid = info.get("conversation_id")
                    if isinstance(cid, str) and cid in id_map:
                        info["conversation_id"] = id_map[cid]
        return atomic_write_text(dst_file, json.dumps(data, indent=2) + "\n")

    if posix_rel == ".system_generated/swarm/board.jsonl":
        try:
            content = src_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        rewritten = _apply_text_replacements(content, replacements)
        return atomic_write_text(dst_file, rewritten)

    return None


def _copy_brain_dir(
    src_brain: Path,
    dst_brain: Path,
    *,
    id_map: Mapping[str, str] | None = None,
    replacements: Mapping[bytes, bytes] | None = None,
) -> int:
    """Safely copy regular files from src_brain to dst_brain, rewriting swarm metadata UUIDs."""
    if not src_brain.is_dir():
        return 0
    bytes_written = 0
    dst_brain.mkdir(parents=True, exist_ok=True)
    for root, dirnames, filenames in os.walk(src_brain, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(src_brain)
        dirnames[:] = [d for d in dirnames if not (root_path / d).is_symlink()]
        target_root = dst_brain / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            src_file = root_path / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue
            dst_file = target_root / fname
            if id_map or replacements:
                handled = _rewrite_swarm_file(
                    rel_root / fname,
                    src_file,
                    dst_file,
                    id_map or {},
                    replacements or {},
                )
                if handled is not None:
                    bytes_written += handled
                    continue
            shutil.copy2(src_file, dst_file)
            bytes_written += dst_file.stat().st_size
    return bytes_written


def _escape_pbtxt_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")


def _sync_annotations_file(
    *,
    src_store_dir: Path,
    dst_store_dir: Path,
    src_cid: str,
    dst_cid: str,
    title: str,
    is_root: bool,
    replacements: Mapping[bytes, bytes],
) -> int:
    src_pbtxt = src_store_dir / "annotations" / f"{src_cid}.pbtxt"
    dst_pbtxt = dst_store_dir / "annotations" / f"{dst_cid}.pbtxt"

    if src_pbtxt.is_file():
        content = src_pbtxt.read_text(encoding="utf-8", errors="ignore")
        ordered = sorted(
            (
                (k.decode("utf-8", errors="ignore"), v.decode("utf-8", errors="ignore"))
                for k, v in replacements.items()
            ),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )
        for old_s, new_s in ordered:
            if old_s and old_s in content:
                content = content.replace(old_s, new_s)
        return atomic_write_text(dst_pbtxt, content)

    if is_root and title:
        return atomic_write_text(dst_pbtxt, f'title:"{_escape_pbtxt_string(title)}"\n')

    return 0


def _ensure_summary_db_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SUMMARY_SCHEMA_SQL)
    with suppress(sqlite3.OperationalError):
        conn.executescript(_FTS_SCHEMA_SQL)


def _upsert_summary_db(
    *,
    dst_store_dir: Path,
    target_store: StoreKind,
    action: SyncAction,
    raw_summaries: Mapping[str, bytes],
) -> None:
    summary_db = dst_store_dir / "conversation_summaries.db"
    summary_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(summary_db), timeout=10.0)
    try:
        _ensure_summary_db_schema(conn)
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")

        for session in action.source_tree.all_sessions():
            dst_cid = action.id_map[session.session_id]
            is_root = session.session_id == action.source_tree.root.session_id
            parent_dst = ""
            if session.parent_conversation_id and session.parent_conversation_id in action.id_map:
                parent_dst = action.id_map[session.parent_conversation_id]

            uris = list(session.workspace_uris)
            if action.target_folder_uri and action.target_folder_uri not in uris:
                uris.insert(0, action.target_folder_uri)
            ws_json = json.dumps(uris)

            last_mod = (
                session.last_modified_time
                if session.last_modified_time and not session.last_modified_time.startswith("0001")
                else now_iso
            )
            last_user = (
                session.last_user_input_time
                if session.last_user_input_time
                and not session.last_user_input_time.startswith("0001")
                else last_mod
            )
            title = action.title if is_root else session.title

            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, source, project_id, agent_name,
                    parent_conversation_id, nesting_depth, battle_id, winning_conversation_id,
                    not_fully_idle, killed, last_user_input_time, last_user_input_step_index,
                    app_data_dir, raw_summary, group_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    title = excluded.title,
                    preview = excluded.preview,
                    step_count = excluded.step_count,
                    last_modified_time = excluded.last_modified_time,
                    workspace_uris = excluded.workspace_uris,
                    status = excluded.status,
                    source = excluded.source,
                    project_id = excluded.project_id,
                    agent_name = excluded.agent_name,
                    parent_conversation_id = excluded.parent_conversation_id,
                    nesting_depth = excluded.nesting_depth,
                    battle_id = excluded.battle_id,
                    winning_conversation_id = excluded.winning_conversation_id,
                    not_fully_idle = excluded.not_fully_idle,
                    killed = excluded.killed,
                    last_user_input_time = excluded.last_user_input_time,
                    last_user_input_step_index = excluded.last_user_input_step_index,
                    app_data_dir = excluded.app_data_dir,
                    raw_summary = excluded.raw_summary,
                    group_id = excluded.group_id
                """,
                (
                    dst_cid,
                    title,
                    session.preview,
                    session.step_count,
                    last_mod,
                    ws_json,
                    "CASCADE_RUN_STATUS_IDLE",
                    "",
                    action.target_project_id,
                    session.agent_name,
                    parent_dst,
                    session.nesting_depth,
                    session.battle_id,
                    action.id_map.get(
                        session.winning_conversation_id, session.winning_conversation_id
                    ),
                    False,
                    False,
                    last_user,
                    session.last_user_input_step_index,
                    target_store.app_data_dir,
                    raw_summaries[dst_cid],
                    session.group_id,
                ),
            )

        if "conversation_parents" in tables:
            for child_src, parent_src in action.source_tree.parent_edges:
                if child_src in action.id_map and parent_src in action.id_map:
                    conn.execute(
                        """
                        INSERT INTO conversation_parents (conversation_id, parent_id)
                        VALUES (?, ?)
                        ON CONFLICT(conversation_id) DO UPDATE SET parent_id = excluded.parent_id
                        """,
                        (action.id_map[child_src], action.id_map[parent_src]),
                    )

        if "conversations_fts" in tables:
            root = action.source_tree.root
            root_dst = action.id_map[root.session_id]
            ws_uri = action.target_folder_uri or (
                root.workspace_uris[0] if root.workspace_uris else ""
            )
            ws_path = file_uri_to_path(ws_uri) if ws_uri else None
            ws_name = ws_path.name if ws_path is not None else ""
            last_mod = root.last_modified_time or now_iso

            conn.execute(
                "DELETE FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1",
                (root_dst,),
            )
            conn.execute(
                """
                INSERT INTO conversations_fts (
                    conversation_id, chunk_index, chunk_first_step, chunk_last_step,
                    last_modified_time, step_count, last_step_created_at, archived,
                    user_step_byte_offsets, agent_step_byte_offsets,
                    title, workspace, project, user_body, agent_body
                ) VALUES (?, -1, 0, ?, ?, ?, ?, 0, '', '', ?, ?, ?, '', '')
                """,
                (
                    root_dst,
                    max(0, root.step_count - 1),
                    last_mod,
                    root.step_count,
                    last_mod,
                    action.title,
                    ws_name,
                    action.target_project_name,
                ),
            )

        conn.commit()
    finally:
        conn.close()


def _rpc_post_json(daemon: DaemonInfo, endpoint: str, payload: dict[str, object]) -> None:
    if daemon.port is None:
        raise RuntimeError("Active Desktop daemon has no HTTP port")
    url = f"http://127.0.0.1:{daemon.port}{endpoint}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": daemon.csrf_token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10.0) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"RPC {endpoint} returned HTTP {resp.status}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"RPC {endpoint} failed: {exc}") from exc


def _to_rfc3339(ts_str: str) -> str:
    """Convert SQLite timestamp to strict RFC3339 UTC string for language_server RPCs."""
    now_rfc = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if not ts_str or not isinstance(ts_str, str):
        return now_rfc
    ts = ts_str.strip()
    if not ts or ts.startswith("0001"):
        return now_rfc
    if " " in ts and "T" not in ts:
        parts = ts.split(" ", 1)
        ts = f"{parts[0]}T{parts[1]}"
    if ts.endswith("+00:00") or ts.endswith("-00:00"):
        ts = f"{ts[:-6]}Z"
    elif not ts.endswith("Z") and "+" not in ts[10:] and "-" not in ts[10:]:
        ts = f"{ts}Z"
    return ts


def _register_via_live_rpc(
    daemon: DaemonInfo,
    action: SyncAction,
) -> None:
    time.sleep(0.5)
    root_dst_cid = action.id_map[action.source_tree.root.session_id]
    for session in action.source_tree.all_sessions():
        dst_cid = action.id_map[session.session_id]
        is_root = session.session_id == action.source_tree.root.session_id
        title = action.title if is_root else session.title
        rfc_last_mod = _to_rfc3339(session.last_modified_time)
        rfc_last_input = _to_rfc3339(session.last_user_input_time or session.last_modified_time)

        uris = list(session.workspace_uris)
        if action.target_folder_uri and action.target_folder_uri not in uris:
            uris.insert(0, action.target_folder_uri)
        ws_entry_uri = action.target_folder_uri or (uris[0] if uris else "")

        traj_meta: dict[str, object] = {
            "initializationStateId": dst_cid,
            "rootConversationId": root_dst_cid,
            "workspaceUris": uris if uris else ([ws_entry_uri] if ws_entry_uri else []),
            "projectId": action.target_project_id,
        }
        if session.parent_conversation_id and session.parent_conversation_id in action.id_map:
            traj_meta["parentConversationId"] = action.id_map[session.parent_conversation_id]

        summary_payload: dict[str, object] = {
            "summary": title,
            "stepCount": session.step_count,
            "lastModifiedTime": rfc_last_mod,
            "status": "CASCADE_RUN_STATUS_IDLE",
            "createdTime": rfc_last_mod,
            "source": "CORTEX_TRAJECTORY_SOURCE_UNSPECIFIED",
            "workspaces": (
                [
                    {
                        "workspaceFolderAbsoluteUri": ws_entry_uri,
                        "gitRootAbsoluteUri": ws_entry_uri,
                    }
                ]
                if ws_entry_uri
                else []
            ),
            "lastUserInputTime": rfc_last_input,
            "lastUserInputStepIndex": max(0, int(session.last_user_input_step_index)),
            "annotations": {"title": title},
            "trajectoryMetadata": traj_meta,
            "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
        }
        _rpc_post_json(
            daemon,
            "/exa.language_server_pb.LanguageServerService/JetboxWriteSummary",
            {"cascadeId": dst_cid, "summary": summary_payload},
        )
        if is_root and action.title:
            _rpc_post_json(
                daemon,
                "/exa.language_server_pb.LanguageServerService/UpdateConversationAnnotations",
                {
                    "cascadeId": dst_cid,
                    "annotations": {"title": action.title},
                    "mergeAnnotations": True,
                },
            )


def _snapshot_target_indexes(
    dst_store_dir: Path,
    target_store: StoreKind,
    backup_root: Path,
    stamp: str,
) -> None:
    target_backup_dir = backup_root / stamp / target_store.value
    summary_db = dst_store_dir / "conversation_summaries.db"
    if summary_db.is_file():
        backup_database(summary_db, target_backup_dir / "conversation_summaries.db")
    proto_cache = dst_store_dir / target_store.proto_cache_name
    if proto_cache.is_file():
        target_backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(proto_cache, target_backup_dir / proto_cache.name)


def execute_sync_plan(
    plan: SyncPlan,
    *,
    dry_run: bool = True,
    live_rpc: bool = False,
    allow_live: bool = False,
    backup: bool = True,
    on_progress: Callable[[SyncProgress], None] | None = None,
) -> SyncResult:
    """Execute a SyncPlan safely. When dry_run=True, performs ZERO filesystem writes."""
    if dry_run:
        return SyncResult(plan=plan, dry_run=True, outcomes=())

    writable = [a for a in plan.actions if a.needs_write]
    if not writable:
        return SyncResult(plan=plan, dry_run=False, outcomes=())

    needs_desktop = any(a.target_store is StoreKind.DESKTOP for a in writable)
    needs_cli = any(a.target_store is StoreKind.CLI for a in writable)

    if needs_desktop and plan.daemon_status.desktop_running and not live_rpc:
        return SyncResult(
            plan=plan,
            dry_run=False,
            blocked_reason=(
                "Desktop daemon is running; close Antigravity Desktop before offline sync "
                "or pass --live-rpc"
            ),
        )

    if needs_cli and plan.daemon_status.cli_running and not allow_live:
        return SyncResult(
            plan=plan,
            dry_run=False,
            blocked_reason=(
                "CLI daemon is running; exit active agy sessions before syncing "
                "or pass --allow-live"
            ),
        )

    state_file = plan.paths.resolved_state_file()
    backup_root = plan.paths.resolved_backup_dir()
    ledger = SyncLedger.load(state_file)
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")

    backed_up_stores: set[StoreKind] = set()
    outcomes: list[ActionOutcome] = []
    ledger_dirty = False

    total_actions = len(writable)
    total_nodes = sum(len(a.source_tree.all_sessions()) for a in writable)
    completed_actions = 0
    completed_nodes = 0
    cumulative_bytes = 0
    succeeded_count = 0
    failed_count = 0
    recent_items: list[tuple[bool, str]] = []

    def _emit(current_action: SyncAction | None, stage: str) -> None:
        if on_progress is None:
            return
        on_progress(
            SyncProgress(
                completed_actions=completed_actions,
                total_actions=total_actions,
                completed_nodes=completed_nodes,
                total_nodes=total_nodes,
                current_action=current_action,
                stage=stage,
                bytes_written=cumulative_bytes,
                succeeded_count=succeeded_count,
                failed_count=failed_count,
                recent_items=tuple(recent_items[-8:]),
            )
        )

    _emit(writable[0], "Preparing sync...")

    for action in writable:
        target_store = action.target_store
        src_dir = plan.paths.dir_for(action.source_store)
        dst_dir = plan.paths.dir_for(target_store)
        use_live_rpc = (
            target_store is StoreKind.DESKTOP and live_rpc and plan.daemon_status.desktop_running
        )
        sessions_in_tree = action.source_tree.all_sessions()
        tree_node_count = len(sessions_in_tree)
        nodes_done_for_action = 0
        arrow = "CLI->Desk" if action.direction is Direction.CLI_TO_DESKTOP else "Desk->CLI"
        short_label = (
            f"{arrow} {action.source_session_id[:8]}->{action.target_session_id[:8]} "
            f"{action.title or '(untitled)'}"
        )

        try:
            if backup and not use_live_rpc and target_store not in backed_up_stores:
                _emit(action, f"Snapshotting {target_store.value} summary indexes...")
                _snapshot_target_indexes(dst_dir, target_store, backup_root, stamp)
                backed_up_stores.add(target_store)

            replacements = build_tree_replacements(action.id_map, src_dir, dst_dir)
            raw_summaries: dict[str, bytes] = {}
            mtimes_sec: dict[str, int] = {}
            total_bytes = 0

            for node_idx, session in enumerate(sessions_in_tree, start=1):
                src_cid = session.session_id
                dst_cid = action.id_map[src_cid]
                is_root = src_cid == action.source_tree.root.session_id
                src_db = session.db_path or (src_dir / "conversations" / f"{src_cid}.db")
                dst_db = dst_dir / "conversations" / f"{dst_cid}.db"
                node_kind = "root" if is_root else f"subagent {node_idx - 1}/{tree_node_count - 1}"
                _emit(action, f"Backing up & transforming {node_kind} ({src_cid[:8]})...")

                if backup and action.kind is ActionKind.UPDATE and dst_db.is_file():
                    backup_conv_db = (
                        backup_root
                        / stamp
                        / target_store.value
                        / "conversations"
                        / f"{dst_cid}.db"
                    )
                    backup_database(dst_db, backup_conv_db)

                ensure_title = (
                    action.title
                    if is_root and action.direction is Direction.CLI_TO_DESKTOP and action.title
                    else None
                )
                node_bytes, node_replacements = _backup_and_transform_conv_db(
                    src_db_path=src_db,
                    dst_db_path=dst_db,
                    dst_cid=dst_cid,
                    target_store=target_store,
                    id_map=action.id_map,
                    target_project_id=action.target_project_id,
                    target_folder_uri=action.target_folder_uri,
                    replacements=replacements,
                    ensure_title=ensure_title,
                    clone_trajectory_id=action.is_clone,
                )

                node_bytes += _copy_brain_dir(
                    src_dir / "brain" / src_cid,
                    dst_dir / "brain" / dst_cid,
                    id_map=action.id_map,
                    replacements=node_replacements,
                )
                node_bytes += _sync_annotations_file(
                    src_store_dir=src_dir,
                    dst_store_dir=dst_dir,
                    src_cid=src_cid,
                    dst_cid=dst_cid,
                    title=action.title if is_root else session.title,
                    is_root=is_root,
                    replacements=node_replacements,
                )
                total_bytes += node_bytes
                cumulative_bytes += node_bytes

                raw_summaries[dst_cid] = transform_raw_summary(
                    session.raw_summary,
                    title=action.title if is_root else session.title,
                    is_root=is_root,
                    id_map=action.id_map,
                    target_project_id=action.target_project_id,
                    target_folder_uri=action.target_folder_uri,
                    replacements=node_replacements,
                    step_count=session.step_count,
                )
                mtimes_sec[dst_cid] = int(dst_db.stat().st_mtime)
                nodes_done_for_action += 1
                completed_nodes += 1
                _emit(action, f"Synced {node_kind} ({node_idx}/{tree_node_count})")

            if use_live_rpc:
                _emit(action, "Registering session via Live RPC...")
                active = plan.daemon_status.active_daemons(StoreKind.DESKTOP)
                if not active:
                    raise RuntimeError("No active Desktop daemon found for --live-rpc")
                _register_via_live_rpc(active[0], action)
            else:
                _emit(action, f"Updating {target_store.value} summary DB & proto cache...")
                _upsert_summary_db(
                    dst_store_dir=dst_dir,
                    target_store=target_store,
                    action=action,
                    raw_summaries=raw_summaries,
                )
                proto_cache_path = dst_dir / target_store.proto_cache_name
                cache_bytes = update_proto_cache(
                    proto_cache_path,
                    raw_summaries,
                    mtimes_sec=mtimes_sec if target_store is StoreKind.DESKTOP else None,
                )
                total_bytes += cache_bytes
                cumulative_bytes += cache_bytes

            if not action.is_clone:
                for session in sessions_in_tree:
                    src_cid = session.session_id
                    dst_cid = action.id_map[src_cid]
                    dst_db = dst_dir / "conversations" / f"{dst_cid}.db"
                    dst_mtime_ns = (
                        dst_db.stat().st_mtime_ns if dst_db.is_file() else session.db_mtime_ns
                    )

                    existing_as_mirror = ledger.get_by_mirror(action.source_store, src_cid)
                    is_node_reverse_mapped = (
                        dst_cid != map_cid(src_cid, action.direction)
                        and map_cid(dst_cid, action.direction.reversed) == src_cid
                    )
                    if (
                        existing_as_mirror is not None
                        and existing_as_mirror.origin_store == target_store.value
                        and existing_as_mirror.origin_cid == dst_cid
                    ) or is_node_reverse_mapped:
                        root_origin_cid = (
                            action.target_session_id
                            if action.is_back_sync
                            else action.source_tree.root.session_id
                        )
                        ledger.record_back_sync(
                            mirror=session,
                            origin_store=target_store,
                            origin_cid=dst_cid,
                            origin_mtime_ns=dst_mtime_ns,
                            tree_root_origin_cid=root_origin_cid,
                            target_project_id=action.target_project_id,
                        )
                    else:
                        ledger.record_sync(
                            origin=session,
                            mirror_store=target_store,
                            mirror_cid=dst_cid,
                            tree_root_origin_cid=action.source_tree.root.session_id,
                            target_project_id=action.target_project_id,
                            mirror_mtime_ns=dst_mtime_ns,
                        )
                ledger_dirty = True

            outcomes.append(
                ActionOutcome(
                    action=action,
                    applied=True,
                    success=True,
                    bytes_written=total_bytes,
                )
            )
            completed_actions += 1
            succeeded_count += 1
            recent_items.append((True, short_label))
            _emit(action, f"Completed {completed_actions}/{total_actions}")
        except Exception as exc:
            outcomes.append(
                ActionOutcome(
                    action=action,
                    applied=False,
                    success=False,
                    error=str(exc),
                )
            )
            completed_nodes += max(0, tree_node_count - nodes_done_for_action)
            completed_actions += 1
            failed_count += 1
            recent_items.append((False, f"{short_label}: {exc}"))
            _emit(action, f"Failed ({completed_actions}/{total_actions}): {exc}")

    if ledger_dirty:
        _emit(None, "Saving sync ledger...")
        ledger.save(state_file)

    _emit(None, "Done")
    return SyncResult(
        plan=plan,
        dry_run=False,
        outcomes=tuple(outcomes),
    )
