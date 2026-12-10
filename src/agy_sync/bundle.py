"""Portable .tar.gz conversation bundle export and import with integrity verification."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import IO, Any, cast

from agy_sync.discovery import (
    StoreDiscovery,
    build_session_trees,
    detect_daemons,
    discover_projects,
    discover_store_sessions,
    resolve_desktop_project,
)
from agy_sync.mapper import (
    SyncLedger,
    _changed_since_watermark,
    _has_unmapped_dst_child,
    _node_is_newer,
)
from agy_sync.models import (
    ActionKind,
    DaemonStatus,
    Direction,
    SessionSummary,
    SessionTree,
    StoreKind,
    StorePaths,
    SyncAction,
)
from agy_sync.protobuf import transform_raw_summary, update_proto_cache
from agy_sync.sqlite_io import atomic_write_bytes, atomic_write_text, backup_database
from agy_sync.sync_engine import (
    _allocate_clone_id_map,
    _backup_and_transform_conv_db,
    _copy_brain_dir,
    _matches_session_filter,
    _register_via_live_rpc,
    _snapshot_target_indexes,
    _sync_annotations_file,
    _upsert_summary_db,
)

BUNDLE_VERSION = 1
_HASH_CHUNK_SIZE = 65536


class BundleError(ValueError):
    """Raised when a bundle cannot be exported, validated, or imported."""


@dataclass(frozen=True)
class ExportResult:
    """Summary of a completed portable bundle export."""

    source_store: StoreKind
    source_host: str
    output_path: str
    session_count: int
    total_nodes: int
    file_count: int
    bytes_written: int
    session_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportAction:
    """A single planned import operation for a bundled root conversation tree."""

    kind: ActionKind
    source_host: str
    source_store: StoreKind
    target_store: StoreKind
    source_session_id: str
    target_session_id: str
    title: str
    reason: str
    source_tree: SessionTree
    id_map: dict[str, str] = field(default_factory=dict)
    target_project_id: str = ""
    target_project_name: str = ""
    target_folder_uri: str = ""
    warnings: tuple[str, ...] = ()
    is_clone: bool = False

    @property
    def needs_write(self) -> bool:
        return self.kind in (ActionKind.CREATE, ActionKind.UPDATE)


@dataclass(frozen=True)
class ImportPlan:
    """Complete read-only import plan computed after bundle validation."""

    source_host: str
    source_store: StoreKind
    source_store_dir: str
    target_store: StoreKind
    paths: StorePaths
    daemon_status: DaemonStatus
    actions: tuple[ImportAction, ...] = ()
    warnings: tuple[str, ...] = ()
    workspace_mappings: tuple[tuple[str, str], ...] = ()

    def count_by_kind(self, kind: ActionKind) -> int:
        return sum(1 for a in self.actions if a.kind is kind)

    @property
    def create_count(self) -> int:
        return self.count_by_kind(ActionKind.CREATE)

    @property
    def update_count(self) -> int:
        return self.count_by_kind(ActionKind.UPDATE)

    @property
    def up_to_date_count(self) -> int:
        return self.count_by_kind(ActionKind.UP_TO_DATE)

    @property
    def conflict_count(self) -> int:
        return self.count_by_kind(ActionKind.CONFLICT)

    @property
    def skip_count(self) -> int:
        return self.count_by_kind(ActionKind.SKIP)

    @property
    def has_changes(self) -> bool:
        return any(a.needs_write for a in self.actions)


@dataclass(frozen=True)
class ImportOutcome:
    """Execution outcome for a single planned import action."""

    action: ImportAction
    applied: bool
    success: bool
    error: str | None = None
    bytes_written: int = 0


@dataclass(frozen=True)
class ImportResult:
    """Aggregate result of executing (or dry-running) a bundle import."""

    plan: ImportPlan
    dry_run: bool
    outcomes: tuple[ImportOutcome, ...] = ()
    blocked_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        if self.blocked_reason is not None:
            return False
        return all(o.success for o in self.outcomes)

    @property
    def applied_count(self) -> int:
        return sum(1 for o in self.outcomes if o.applied and o.success)

    @property
    def failed_count(self) -> int:
        return sum(1 for o in self.outcomes if not o.success)


def import_cid(source_host: str, target_store: StoreKind, src_cid: str) -> str:
    """Deterministically map a remote session UUID to a collision-free local target UUID."""
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_OID,
            f"antigravity-import:{source_host}:{target_store.value}:{src_cid}",
        )
    )


def parse_workspace_mapping(spec: str) -> tuple[str, str]:
    """Parse an OLD_PREFIX=NEW_PREFIX workspace mapping specification."""
    if "=" not in spec:
        raise ValueError(
            f"Invalid --map-workspace value '{spec}': expected OLD_PREFIX=NEW_PREFIX"
        )
    old_raw, new_raw = spec.split("=", 1)
    old_prefix = old_raw.strip()
    new_prefix = new_raw.strip()
    if not old_prefix or not new_prefix:
        raise ValueError(
            f"Invalid --map-workspace value '{spec}': both OLD_PREFIX and NEW_PREFIX must be set"
        )
    return old_prefix, new_prefix


def _normalize_prefix(prefix: str) -> str:
    cleaned = prefix.replace("\\", "/")
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned


def remap_workspace_uri(uri: str, workspace_mappings: Sequence[tuple[str, str]]) -> str:
    """Rewrite a single workspace URI or path using longest-prefix segment-boundary matching."""
    if not uri or not workspace_mappings:
        return uri
    ordered = sorted(
        ((_normalize_prefix(old), _normalize_prefix(new)) for old, new in workspace_mappings),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    for old_norm, new_norm in ordered:
        if not old_norm:
            continue
        file_old = f"file://{old_norm}"
        file_new = f"file://{new_norm}"
        if uri == file_old:
            return file_new
        if uri.startswith(file_old + "/"):
            return file_new + uri[len(file_old) :]
        if uri == old_norm:
            return new_norm
        if uri.startswith(old_norm + "/"):
            return new_norm + uri[len(old_norm) :]
    return uri


def remap_workspace_uris(
    uris: Sequence[str],
    workspace_mappings: Sequence[tuple[str, str]],
) -> tuple[str, ...]:
    """Rewrite a sequence of workspace URIs according to workspace_mappings."""
    if not workspace_mappings:
        return tuple(uris)
    return tuple(remap_workspace_uri(u, workspace_mappings) for u in uris)


def build_import_replacements(
    id_map: Mapping[str, str],
    source_store_dir: str,
    dst_dir: Path,
    workspace_mappings: Sequence[tuple[str, str]] = (),
) -> dict[bytes, bytes]:
    """Build ordered byte replacement pairs for cross-host/cross-OS import rewriting."""
    src_posix = _normalize_prefix(source_store_dir)
    dst_posix = _normalize_prefix(dst_dir.resolve().as_posix())
    src_name = PurePosixPath(src_posix).name
    dst_name = dst_dir.name

    replacements: dict[bytes, bytes] = {}
    for old_cid, new_cid in id_map.items():
        if not old_cid:
            continue
        pairs: list[tuple[str, str]] = [
            (f"file://{src_posix}/brain/{old_cid}", f"file://{dst_posix}/brain/{new_cid}"),
            (f"{src_posix}/brain/{old_cid}", f"{dst_posix}/brain/{new_cid}"),
            (f"{src_name}/brain/{old_cid}", f"{dst_name}/brain/{new_cid}"),
        ]
        if old_cid != new_cid:
            pairs.append((old_cid, new_cid))
        for old_s, new_s in pairs:
            if old_s and old_s != new_s:
                replacements[old_s.encode("utf-8")] = new_s.encode("utf-8")

    for old_prefix, new_prefix in workspace_mappings:
        old_clean = _normalize_prefix(old_prefix)
        new_clean = _normalize_prefix(new_prefix)
        if not old_clean or old_clean == new_clean:
            continue
        for old_s, new_s in (
            (f"file://{old_clean}", f"file://{new_clean}"),
            (old_clean, new_clean),
        ):
            if old_s != new_s:
                replacements[old_s.encode("utf-8")] = new_s.encode("utf-8")

    return replacements


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class _CountingStream:
    """Thin writable binary stream wrapper that counts total bytes written."""

    def __init__(self, inner: IO[bytes]) -> None:
        self._inner = inner
        self.bytes_written = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        written = self._inner.write(data)
        self.bytes_written += written
        return written

    def flush(self) -> None:
        self._inner.flush()


def _serialize_session_summary(
    session: SessionSummary,
    *,
    raw_summary_file: str | None,
) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "store": session.store.value,
        "title": session.title,
        "project_id": session.project_id,
        "workspace_uris": list(session.workspace_uris),
        "source": session.source,
        "step_count": session.step_count,
        "last_modified_ms": session.last_modified_ms,
        "created_ms": session.created_ms,
        "app_data_dir": session.app_data_dir,
        "parent_conversation_id": session.parent_conversation_id,
        "raw_summary_file": raw_summary_file,
        "is_subagent": session.is_subagent,
        "preview": session.preview,
        "last_modified_time": session.last_modified_time,
        "last_user_input_time": session.last_user_input_time,
        "last_user_input_step_index": session.last_user_input_step_index,
        "status": session.status,
        "agent_name": session.agent_name,
        "nesting_depth": session.nesting_depth,
        "battle_id": session.battle_id,
        "winning_conversation_id": session.winning_conversation_id,
        "not_fully_idle": session.not_fully_idle,
        "killed": session.killed,
        "group_id": session.group_id,
        "summary_source_str": session.summary_source_str,
    }


def _validate_session_id(cid: str) -> str:
    if (
        not cid
        or cid in (".", "..")
        or "/" in cid
        or "\\" in cid
        or "\x00" in cid
        or ":" in cid
        or ".." in cid
    ):
        raise BundleError(f"Invalid session_id in manifest: {cid!r}")
    return cid


def _deserialize_session_summary(
    data: Mapping[str, Any],
    *,
    source_store: StoreKind,
    extract_dir: Path,
    workspace_mappings: Sequence[tuple[str, str]],
    manifest_only: bool = False,
) -> SessionSummary:
    cid = _validate_session_id(str(data.get("session_id") or "").strip())

    db_path: Path | None = None
    db_mtime_ns = 0
    raw_summary: bytes | None = None
    if not manifest_only:
        db_path = _resolve_safe_rel_path(extract_dir, f"conversations/{cid}.db")
        if not db_path.is_file():
            raise BundleError(f"Bundled conversation database is missing: conversations/{cid}.db")
        db_mtime_ns = db_path.stat().st_mtime_ns

        raw_summary_file = data.get("raw_summary_file")
        if isinstance(raw_summary_file, str) and raw_summary_file.strip():
            rs_path = _resolve_safe_rel_path(extract_dir, raw_summary_file)
            if not rs_path.is_file():
                raise BundleError(f"Bundled raw_summary file is missing: {raw_summary_file}")
            raw_summary = rs_path.read_bytes()

    raw_uris = data.get("workspace_uris")
    uris_list = (
        [str(u).strip() for u in raw_uris if str(u).strip()]
        if isinstance(raw_uris, list)
        else []
    )
    remapped_uris = remap_workspace_uris(uris_list, workspace_mappings)

    parent_raw = data.get("parent_conversation_id")
    parent_cid = (
        str(parent_raw).strip() if isinstance(parent_raw, str) and parent_raw.strip() else None
    )

    return SessionSummary(
        session_id=cid,
        store=source_store,
        title=str(data.get("title") or ""),
        project_id=str(data.get("project_id") or ""),
        workspace_uris=remapped_uris,
        source=int(data.get("source") or source_store.trajectory_source_int),
        step_count=int(data.get("step_count") or 0),
        last_modified_ms=int(data.get("last_modified_ms") or 0),
        created_ms=int(data.get("created_ms") or 0),
        app_data_dir=str(data.get("app_data_dir") or source_store.app_data_dir),
        parent_conversation_id=parent_cid,
        raw_summary=raw_summary,
        db_path=db_path,
        db_mtime_ns=db_mtime_ns,
        is_subagent=bool(data.get("is_subagent", False)),
        preview=str(data.get("preview") or ""),
        last_modified_time=str(data.get("last_modified_time") or ""),
        last_user_input_time=str(data.get("last_user_input_time") or ""),
        last_user_input_step_index=int(data.get("last_user_input_step_index", -1)),
        status=str(data.get("status") or ""),
        agent_name=str(data.get("agent_name") or ""),
        nesting_depth=int(data.get("nesting_depth") or 0),
        battle_id=str(data.get("battle_id") or ""),
        winning_conversation_id=str(data.get("winning_conversation_id") or ""),
        not_fully_idle=bool(data.get("not_fully_idle", False)),
        killed=bool(data.get("killed", False)),
        group_id=str(data.get("group_id") or ""),
        summary_source_str=str(data.get("summary_source_str") or ""),
    )


def _validate_rel_posix_path(name: str) -> str:
    """Validate and normalize a relative POSIX archive member path."""
    if not name or "\x00" in name:
        raise BundleError(f"Unsafe archive path: {name!r}")
    if name.startswith(("/", "\\")):
        raise BundleError(f"Absolute archive path rejected: {name!r}")
    if "\\" in name:
        raise BundleError(f"Backslash archive path rejected: {name!r}")
    if len(name) >= 2 and name[1] == ":":
        raise BundleError(f"Drive-qualified archive path rejected: {name!r}")

    posix = PurePosixPath(name)
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts:
        raise BundleError(f"Empty archive path rejected: {name!r}")
    if any(part == ".." or part.startswith("/") for part in parts):
        raise BundleError(f"Path traversal rejected in archive: {name!r}")
    return "/".join(parts)


def _resolve_safe_rel_path(root: Path, rel_path: str) -> Path:
    normalized = _validate_rel_posix_path(rel_path)
    root_resolved = root.resolve()
    candidate = (root_resolved / normalized).resolve()
    if not candidate.is_relative_to(root_resolved) or candidate == root_resolved:
        raise BundleError(f"Archive path escapes staging directory: {rel_path!r}")
    return candidate


def _extract_tarball_safely(tar_path: Path, extract_dir: Path) -> set[str]:
    """Validate every tar member before extracting; return set of extracted relative file paths."""
    extract_root = extract_dir.resolve()
    try:
        with tarfile.open(tar_path, mode="r:gz") as tf:
            members = tf.getmembers()
            validated_files: list[tuple[tarfile.TarInfo, str, Path]] = []
            validated_dirs: list[Path] = []
            seen_files: set[str] = set()

            for member in members:
                if (
                    member.issym()
                    or member.islnk()
                    or member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise BundleError(
                        f"Unsupported tar member type rejected (symlink/link/device): "
                        f"{member.name!r}"
                    )
                if not (member.isfile() or member.isdir()):
                    raise BundleError(f"Unsupported tar member type rejected: {member.name!r}")

                if member.isdir() and member.name in (".", "./"):
                    continue

                norm = _validate_rel_posix_path(member.name)
                target = (extract_root / norm).resolve()
                if not target.is_relative_to(extract_root) or target == extract_root:
                    raise BundleError(f"Tar member escapes staging directory: {member.name!r}")

                if member.isdir():
                    validated_dirs.append(target)
                else:
                    if norm in seen_files:
                        raise BundleError(f"Duplicate tar member rejected: {norm!r}")
                    seen_files.add(norm)
                    validated_files.append((member, norm, target))

            for dir_target in validated_dirs:
                dir_target.mkdir(parents=True, exist_ok=True)

            for member, _norm, file_target in validated_files:
                file_target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise BundleError(f"Could not read tar member: {member.name!r}")
                with extracted, file_target.open("wb") as out_handle:
                    shutil.copyfileobj(extracted, out_handle)

            return seen_files
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise BundleError(f"Invalid or corrupted .tar.gz bundle: {exc}") from exc


def export_sessions(
    paths: StorePaths,
    source_store: StoreKind,
    *,
    output_path: Path | str,
    session_ids: set[str] | None = None,
    export_all: bool = False,
    output_stream: IO[bytes] | None = None,
    manifest_only: bool = False,
    include_subagents: bool = True,
) -> ExportResult:
    """Export selected sessions from a store into a portable, integrity-checked .tar.gz bundle.

    Strictly read-only on the source store. When output_path == "-", streams compressed
    .tar.gz bytes directly to output_stream (default: sys.stdout.buffer).
    """
    if export_all and session_ids:
        raise BundleError("Cannot combine --all with -s/--session.")
    if not export_all and not session_ids:
        raise BundleError("Specify at least one -s/--session <uuid> or --all to export.")

    src_dir = paths.dir_for(source_store)
    discovery = discover_store_sessions(src_dir, source_store)
    trees = build_session_trees(discovery)

    if export_all:
        selected_trees = trees
    else:
        selected_trees = [
            tree for tree in trees if _matches_session_filter(tree.root.session_id, session_ids)
        ]

    if not selected_trees:
        raise BundleError(f"No matching sessions found in {source_store.value} store to export.")

    source_host = socket.gethostname()
    source_store_dir = src_dir.resolve().as_posix()
    source_home = Path.home().resolve().as_posix()

    with tempfile.TemporaryDirectory(prefix="agy-sync-export-") as tmp_dir_str:
        staging_dir = Path(tmp_dir_str)
        manifest_sessions: list[dict[str, Any]] = []
        total_nodes = 0

        for tree in selected_trees:
            root_entry: dict[str, Any] | None = None
            subagent_entries: list[dict[str, Any]] = []

            sessions_to_export = tree.all_sessions() if include_subagents else (tree.root,)
            for session in sessions_to_export:
                total_nodes += 1
                cid = session.session_id
                raw_summary_rel: str | None = None
                if not manifest_only:
                    src_db = session.db_path or (src_dir / "conversations" / f"{cid}.db")
                    if not src_db.is_file():
                        raise BundleError(f"Source conversation database missing: {src_db}")

                    dst_db = staging_dir / "conversations" / f"{cid}.db"
                    backup_database(src_db, dst_db, verify_integrity=True)

                    src_brain = src_dir / "brain" / cid
                    if src_brain.is_dir() and not src_brain.is_symlink():
                        _copy_brain_dir(src_brain, staging_dir / "brain" / cid)

                    src_ann = src_dir / "annotations" / f"{cid}.pbtxt"
                    if src_ann.is_file() and not src_ann.is_symlink():
                        dst_ann = staging_dir / "annotations" / f"{cid}.pbtxt"
                        dst_ann.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_ann, dst_ann)

                    if session.raw_summary is not None:
                        raw_summary_rel = f"raw_summaries/{cid}.pb"
                        atomic_write_bytes(staging_dir / raw_summary_rel, session.raw_summary)

                serialized = _serialize_session_summary(
                    session,
                    raw_summary_file=raw_summary_rel,
                )
                if cid == tree.root.session_id:
                    root_entry = serialized
                else:
                    subagent_entries.append(serialized)

            if root_entry is None:
                raise BundleError(f"Failed to serialize root session {tree.root.session_id}")

            manifest_sessions.append(
                {
                    "root": root_entry,
                    "subagents": subagent_entries,
                    "parent_edges": (
                        [[c, p] for c, p in tree.parent_edges] if include_subagents else []
                    ),
                    "workspace_uris": list(tree.root.workspace_uris),
                }
            )

        files_map: dict[str, str] = {}
        for root_str, dirnames, filenames in os.walk(staging_dir, followlinks=False):
            root_path = Path(root_str)
            dirnames.sort()
            for fname in sorted(filenames):
                fpath = root_path / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(staging_dir).as_posix()
                files_map[rel] = _sha256_file(fpath)

        manifest = {
            "version": BUNDLE_VERSION,
            "manifest_only": manifest_only,
            "created_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source_host": source_host,
            "source_store": source_store.value,
            "source_store_dir": source_store_dir,
            "source_home": source_home,
            "sessions": manifest_sessions,
            "files": files_map,
        }
        manifest_path = staging_dir / "manifest.json"
        atomic_write_text(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")

        out_str = str(output_path)
        if out_str == "-":
            raw_stream = output_stream if output_stream is not None else sys.stdout.buffer
            counting = _CountingStream(raw_stream)
            with (
                gzip.GzipFile(
                    fileobj=cast(IO[bytes], counting),
                    mode="wb",
                    compresslevel=6,
                ) as gz,
                tarfile.open(fileobj=cast(IO[bytes], gz), mode="w|") as tf,
            ):
                tf.add(manifest_path, arcname="manifest.json", recursive=False)
                for rel in sorted(files_map):
                    tf.add(staging_dir / rel, arcname=rel, recursive=False)
            counting.flush()
            bytes_written = counting.bytes_written
            final_output = "-"
        else:
            out_file = Path(out_str).expanduser()
            out_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=out_file.parent,
                prefix=f".{out_file.name}.",
                suffix=".tmp",
            )
            os.close(fd)
            tmp_tar = Path(tmp_name)
            try:
                with tarfile.open(tmp_tar, mode="w:gz", compresslevel=6) as tf:
                    tf.add(manifest_path, arcname="manifest.json", recursive=False)
                    for rel in sorted(files_map):
                        tf.add(staging_dir / rel, arcname=rel, recursive=False)
                bytes_written = tmp_tar.stat().st_size
                os.replace(tmp_tar, out_file)
            except BaseException:
                tmp_tar.unlink(missing_ok=True)
                raise
            final_output = str(out_file)

    return ExportResult(
        source_store=source_store,
        source_host=source_host,
        output_path=final_output,
        session_count=len(selected_trees),
        total_nodes=total_nodes,
        file_count=len(files_map),
        bytes_written=bytes_written,
        session_ids=tuple(t.root.session_id for t in selected_trees),
    )


def _validate_and_load_manifest(
    extract_dir: Path,
    extracted_files: set[str],
) -> dict[str, Any]:
    manifest_path = extract_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BundleError("Bundle is missing manifest.json")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundleError(f"Failed to parse manifest.json: {exc}") from exc

    if not isinstance(manifest, dict):
        raise BundleError("manifest.json must be a JSON object")
    if manifest.get("version") != BUNDLE_VERSION:
        raise BundleError(f"Unsupported bundle version: {manifest.get('version')!r}")

    source_host = manifest.get("source_host")
    if not isinstance(source_host, str) or not source_host.strip():
        raise BundleError("manifest.json missing valid source_host")

    source_store_str = manifest.get("source_store")
    if source_store_str not in (StoreKind.CLI.value, StoreKind.DESKTOP.value):
        raise BundleError(f"manifest.json has invalid source_store: {source_store_str!r}")

    source_store_dir = manifest.get("source_store_dir")
    if not isinstance(source_store_dir, str) or not source_store_dir.strip():
        raise BundleError("manifest.json missing valid source_store_dir")

    sessions = manifest.get("sessions")
    if not isinstance(sessions, list):
        raise BundleError("manifest.json missing valid sessions list")

    files_map = manifest.get("files")
    if not isinstance(files_map, dict):
        raise BundleError("manifest.json missing valid files checksum map")

    expected_rel_paths: set[str] = set()
    for rel_raw, expected_sha in files_map.items():
        if not isinstance(rel_raw, str) or not isinstance(expected_sha, str):
            raise BundleError("manifest.json files map must map string paths to SHA-256 strings")
        norm = _validate_rel_posix_path(rel_raw)
        if norm == "manifest.json":
            raise BundleError("manifest.json must not list itself in files map")
        expected_rel_paths.add(norm)
        target_file = _resolve_safe_rel_path(extract_dir, norm)
        if not target_file.is_file():
            raise BundleError(f"Bundle is missing declared file: {norm}")
        actual_sha = _sha256_file(target_file)
        if actual_sha != expected_sha.strip().lower():
            raise BundleError(
                f"SHA-256 checksum mismatch for {norm}: "
                f"expected {expected_sha.strip().lower()}, got {actual_sha}"
            )

    unexpected = extracted_files - expected_rel_paths - {"manifest.json"}
    if unexpected:
        sample = ", ".join(sorted(unexpected)[:5])
        raise BundleError(f"Bundle contains unverified files not listed in manifest.json: {sample}")

    return manifest


def _classify_import_tree(
    tree: SessionTree,
    *,
    origin_store_key: str,
    id_map: Mapping[str, str],
    dst_sessions: Mapping[str, SessionSummary],
    ledger: SyncLedger,
    force: bool,
) -> tuple[ActionKind, str, tuple[str, ...]]:
    root = tree.root
    dst_cid = id_map[root.session_id]
    existing_dst = dst_sessions.get(dst_cid)
    if existing_dst is None:
        return ActionKind.CREATE, "new imported session", ()

    source_changed = _node_is_newer(root, existing_dst)
    if not source_changed:
        for desc in tree.descendants:
            desc_dst = dst_sessions.get(id_map[desc.session_id])
            if desc_dst is None or _node_is_newer(desc, desc_dst):
                source_changed = True
                break

    origin_rec = ledger.get_by_origin_key(origin_store_key, root.session_id)
    if origin_rec is not None:
        dst_diverged = _changed_since_watermark(
            existing_dst,
            origin_rec.mirror_step_count,
            origin_rec.mirror_last_modified_time,
            origin_rec.mirror_mtime_ns,
        )
        if not dst_diverged:
            for desc in tree.descendants:
                desc_dst = dst_sessions.get(id_map[desc.session_id])
                if desc_dst is None:
                    continue
                desc_rec = ledger.get_by_origin_key(origin_store_key, desc.session_id)
                if desc_rec is not None and _changed_since_watermark(
                    desc_dst,
                    desc_rec.mirror_step_count,
                    desc_rec.mirror_last_modified_time,
                    desc_rec.mirror_mtime_ns,
                ):
                    dst_diverged = True
                    break
        if not dst_diverged and _has_unmapped_dst_child(dst_sessions, set(id_map.values())):
            dst_diverged = True

        src_changed_since_import = (
            _changed_since_watermark(
                root,
                origin_rec.source_step_count,
                origin_rec.source_last_modified_time,
            )
            or source_changed
        )
        if dst_diverged and src_changed_since_import:
            if force:
                return (
                    ActionKind.UPDATE,
                    "forced overwrite of diverged local target",
                    ("local target had independent edits; overwriting due to --force",),
                )
            return (
                ActionKind.CONFLICT,
                "diverged: both imported source and local target modified since last import",
                ("re-run with --force to overwrite local target",),
            )

    if source_changed:
        return ActionKind.UPDATE, "bundle has newer steps, timestamp, or descendants", ()

    if force:
        return ActionKind.UPDATE, "forced re-import", ()

    return ActionKind.UP_TO_DATE, "target session is up to date", ()


def _to_sync_action(action: ImportAction) -> SyncAction:
    """Adapt an ImportAction for sync_engine's summary DB and Live RPC helpers."""
    direction = (
        Direction.CLI_TO_DESKTOP
        if action.target_store is StoreKind.DESKTOP
        else Direction.DESKTOP_TO_CLI
    )
    return SyncAction(
        kind=action.kind,
        direction=direction,
        source_store=action.source_store,
        target_store=action.target_store,
        source_session_id=action.source_session_id,
        target_session_id=action.target_session_id,
        title=action.title,
        reason=action.reason,
        source_tree=action.source_tree,
        id_map=action.id_map,
        target_project_id=action.target_project_id,
        target_project_name=action.target_project_name,
        target_folder_uri=action.target_folder_uri,
        warnings=action.warnings,
        is_back_sync=False,
        is_clone=action.is_clone,
    )


def _plan_import_from_extracted(
    *,
    extract_dir: Path,
    manifest: Mapping[str, Any],
    paths: StorePaths,
    target_store: StoreKind,
    project_override: str | None,
    workspace_mappings: Sequence[tuple[str, str]],
    as_new: bool,
    force: bool,
) -> ImportPlan:
    source_host = str(manifest["source_host"])
    source_store = StoreKind(str(manifest["source_store"]))
    source_store_dir = str(manifest["source_store_dir"])
    origin_store_key = f"import:{source_host}:{source_store.value}"

    projects = discover_projects(paths.config_dir)
    dst_dir = paths.dir_for(target_store)
    dst_discovery: StoreDiscovery = discover_store_sessions(dst_dir, target_store)
    other_discovery: StoreDiscovery = discover_store_sessions(
        paths.dir_for(target_store.other), target_store.other
    )
    daemon_status = detect_daemons(paths)
    ledger = SyncLedger.load(paths.resolved_state_file())

    used_clone_cids = set(dst_discovery.sessions.keys()) | set(other_discovery.sessions.keys())

    actions: list[ImportAction] = []
    warnings: list[str] = []

    raw_sessions = manifest["sessions"]
    for entry in raw_sessions:
        if not isinstance(entry, dict):
            raise BundleError("Invalid session entry in manifest.json")
        raw_root = entry.get("root")
        if not isinstance(raw_root, dict):
            raise BundleError("Session entry in manifest.json is missing root metadata")

        root = _deserialize_session_summary(
            raw_root,
            source_store=source_store,
            extract_dir=extract_dir,
            workspace_mappings=workspace_mappings,
            manifest_only=bool(manifest.get("manifest_only", False)),
        )
        raw_subs = entry.get("subagents") or []
        if not isinstance(raw_subs, list):
            raise BundleError("Session entry subagents must be a list")
        descendants = tuple(
            _deserialize_session_summary(
                sub,
                source_store=source_store,
                extract_dir=extract_dir,
                workspace_mappings=workspace_mappings,
                manifest_only=bool(manifest.get("manifest_only", False)),
            )
            for sub in raw_subs
            if isinstance(sub, dict)
        )
        raw_edges = entry.get("parent_edges") or []
        parent_edges: list[tuple[str, str]] = []
        if isinstance(raw_edges, list):
            for edge in raw_edges:
                if isinstance(edge, list) and len(edge) == 2:
                    parent_edges.append((str(edge[0]), str(edge[1])))

        tree = SessionTree(
            root=root,
            descendants=descendants,
            parent_edges=tuple(parent_edges),
        )

        if as_new:
            id_map = _allocate_clone_id_map(tree, used_clone_cids)
            is_clone = True
            kind = ActionKind.CREATE
            reason = "import as new standalone session"
            action_warnings: tuple[str, ...] = ()
        else:
            id_map = {
                s.session_id: import_cid(source_host, target_store, s.session_id)
                for s in tree.all_sessions()
            }
            is_clone = False
            kind, reason, action_warnings = _classify_import_tree(
                tree,
                origin_store_key=origin_store_key,
                id_map=id_map,
                dst_sessions=dst_discovery.sessions,
                ledger=ledger,
                force=force,
            )

        if target_store is StoreKind.DESKTOP:
            target_project_id, target_project_name, target_folder_uri = resolve_desktop_project(
                root.workspace_uris,
                projects,
                override=project_override,
            )
            if (
                target_project_id == "outside-of-project"
                and kind in (ActionKind.CREATE, ActionKind.UPDATE)
            ):
                action_warnings = (
                    *action_warnings,
                    "no matching Desktop project; assigning outside-of-project",
                )
        else:
            target_project_id = "default-cli-project"
            target_project_name = "CLI Project"
            target_folder_uri = ""

        actions.append(
            ImportAction(
                kind=kind,
                source_host=source_host,
                source_store=source_store,
                target_store=target_store,
                source_session_id=root.session_id,
                target_session_id=id_map[root.session_id],
                title=root.title or root.preview[:60] or root.session_id,
                reason=reason,
                source_tree=tree,
                id_map=id_map,
                target_project_id=target_project_id,
                target_project_name=target_project_name,
                target_folder_uri=target_folder_uri,
                warnings=action_warnings,
                is_clone=is_clone,
            )
        )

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

    return ImportPlan(
        source_host=source_host,
        source_store=source_store,
        source_store_dir=source_store_dir,
        target_store=target_store,
        paths=paths,
        daemon_status=daemon_status,
        actions=tuple(actions),
        warnings=tuple(warnings),
        workspace_mappings=tuple(workspace_mappings),
    )


def _copy_stream_with_progress(
    in_stream: IO[bytes],
    out_path: Path,
    *,
    progress_stream: IO[str] | None = None,
) -> int:
    """Stream bytes from in_stream to out_path, optionally reporting MB progress to stderr."""
    total = 0
    last_report = 0
    chunk_size = 256 * 1024
    report_step = 2 * 1024 * 1024
    is_tty = bool(progress_stream is not None and progress_stream.isatty())

    with out_path.open("wb") as out_handle:
        while True:
            chunk = in_stream.read(chunk_size)
            if not chunk:
                break
            out_handle.write(chunk)
            total += len(chunk)
            if progress_stream is not None and total - last_report >= report_step:
                last_report = total
                mb = total / (1024 * 1024)
                end_ch = "\r" if is_tty else "\n"
                progress_stream.write(f"Receiving bundle: {mb:.1f} MB...{end_ch}")
                progress_stream.flush()

    if progress_stream is not None and total > 0:
        mb = total / (1024 * 1024)
        progress_stream.write(f"Received bundle: {mb:.1f} MB. Extracting & validating...\n")
        progress_stream.flush()
    return total


def import_bundle(
    bundle_path: Path | str,
    paths: StorePaths,
    target_store: StoreKind,
    *,
    project_override: str | None = None,
    workspace_mappings: Sequence[tuple[str, str]] = (),
    as_new: bool = False,
    force: bool = False,
    dry_run: bool = True,
    live_rpc: bool = False,
    allow_live: bool = False,
    backup: bool = True,
    input_stream: IO[bytes] | None = None,
    progress_stream: IO[str] | None = None,
) -> ImportResult:
    """Validate and import a portable .tar.gz bundle into target_store (dry-run by default).

    When bundle_path == "-", reads the .tar.gz archive from input_stream (default:
    sys.stdin.buffer) into a temporary directory before validation.
    """
    with tempfile.TemporaryDirectory(prefix="agy-sync-import-") as tmp_dir_str:
        tmp_root = Path(tmp_dir_str)
        extract_dir = tmp_root / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        bundle_str = str(bundle_path)
        if bundle_str == "-":
            in_stream = input_stream if input_stream is not None else sys.stdin.buffer
            tar_path = tmp_root / "stdin_bundle.tar.gz"
            received = _copy_stream_with_progress(
                in_stream,
                tar_path,
                progress_stream=progress_stream,
            )
            if received == 0:
                raise BundleError("Received empty bundle stream on stdin")
        else:
            tar_path = Path(bundle_str).expanduser()
            if not tar_path.is_file():
                raise BundleError(f"Bundle file does not exist: {tar_path}")

        extracted_files = _extract_tarball_safely(tar_path, extract_dir)
        manifest = _validate_and_load_manifest(extract_dir, extracted_files)

        plan = _plan_import_from_extracted(
            extract_dir=extract_dir,
            manifest=manifest,
            paths=paths,
            target_store=target_store,
            project_override=project_override,
            workspace_mappings=workspace_mappings,
            as_new=as_new,
            force=force,
        )

        if dry_run:
            return ImportResult(plan=plan, dry_run=True, outcomes=())

        if bool(manifest.get("manifest_only", False)):
            raise BundleError(
                "Cannot --apply a manifest-only dry-run bundle; re-export without --manifest-only."
            )

        writable = [a for a in plan.actions if a.needs_write]
        if not writable:
            return ImportResult(plan=plan, dry_run=False, outcomes=())

        if (
            target_store is StoreKind.DESKTOP
            and plan.daemon_status.desktop_running
            and not live_rpc
        ):
            return ImportResult(
                plan=plan,
                dry_run=False,
                blocked_reason=(
                    "Desktop daemon is running; close Antigravity Desktop before offline import "
                    "or pass --live-rpc"
                ),
            )

        if target_store is StoreKind.CLI and plan.daemon_status.cli_running and not allow_live:
            return ImportResult(
                plan=plan,
                dry_run=False,
                blocked_reason=(
                    "CLI daemon is running; exit active agy sessions before importing "
                    "or pass --allow-live"
                ),
            )

        dst_dir = paths.dir_for(target_store)
        state_file = paths.resolved_state_file()
        backup_root = paths.resolved_backup_dir()
        ledger = SyncLedger.load(state_file)
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
        origin_store_key = f"import:{plan.source_host}:{plan.source_store.value}"
        use_live_rpc = (
            target_store is StoreKind.DESKTOP and live_rpc and plan.daemon_status.desktop_running
        )

        backed_up_index = False
        ledger_dirty = False
        outcomes: list[ImportOutcome] = []

        for action in writable:
            try:
                if backup and not use_live_rpc and not backed_up_index:
                    _snapshot_target_indexes(dst_dir, target_store, backup_root, stamp)
                    backed_up_index = True

                replacements = build_import_replacements(
                    action.id_map,
                    plan.source_store_dir,
                    dst_dir,
                    plan.workspace_mappings,
                )
                raw_summaries: dict[str, bytes] = {}
                mtimes_sec: dict[str, int] = {}
                total_bytes = 0

                for session in action.source_tree.all_sessions():
                    src_cid = session.session_id
                    dst_cid = action.id_map[src_cid]
                    is_root = src_cid == action.source_tree.root.session_id
                    src_db = session.db_path or (extract_dir / "conversations" / f"{src_cid}.db")
                    dst_db = dst_dir / "conversations" / f"{dst_cid}.db"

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
                        if is_root and target_store is StoreKind.DESKTOP and action.title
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
                        extract_dir / "brain" / src_cid,
                        dst_dir / "brain" / dst_cid,
                        id_map=action.id_map,
                        replacements=node_replacements,
                    )
                    node_bytes += _sync_annotations_file(
                        src_store_dir=extract_dir,
                        dst_store_dir=dst_dir,
                        src_cid=src_cid,
                        dst_cid=dst_cid,
                        title=action.title if is_root else session.title,
                        is_root=is_root,
                        replacements=node_replacements,
                    )
                    total_bytes += node_bytes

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

                sync_adapter = _to_sync_action(action)
                if use_live_rpc:
                    active = plan.daemon_status.active_daemons(StoreKind.DESKTOP)
                    if not active:
                        raise RuntimeError("No active Desktop daemon found for --live-rpc")
                    _register_via_live_rpc(active[0], sync_adapter)
                else:
                    _upsert_summary_db(
                        dst_store_dir=dst_dir,
                        target_store=target_store,
                        action=sync_adapter,
                        raw_summaries=raw_summaries,
                    )
                    proto_cache_path = dst_dir / target_store.proto_cache_name
                    total_bytes += update_proto_cache(
                        proto_cache_path,
                        raw_summaries,
                        mtimes_sec=mtimes_sec if target_store is StoreKind.DESKTOP else None,
                    )

                if not action.is_clone:
                    for session in action.source_tree.all_sessions():
                        src_cid = session.session_id
                        dst_cid = action.id_map[src_cid]
                        dst_db = dst_dir / "conversations" / f"{dst_cid}.db"
                        dst_mtime_ns = (
                            dst_db.stat().st_mtime_ns
                            if dst_db.is_file()
                            else session.db_mtime_ns
                        )
                        ledger.record_import(
                            origin_store_key=origin_store_key,
                            origin=session,
                            target_store=target_store,
                            target_cid=dst_cid,
                            tree_root_origin_cid=action.source_tree.root.session_id,
                            target_project_id=action.target_project_id,
                            target_mtime_ns=dst_mtime_ns,
                        )
                    ledger_dirty = True

                outcomes.append(
                    ImportOutcome(
                        action=action,
                        applied=True,
                        success=True,
                        bytes_written=total_bytes,
                    )
                )
            except Exception as exc:
                outcomes.append(
                    ImportOutcome(
                        action=action,
                        applied=False,
                        success=False,
                        error=str(exc),
                    )
                )

        if ledger_dirty:
            ledger.save(state_file)

        return ImportResult(
            plan=plan,
            dry_run=False,
            outcomes=tuple(outcomes),
        )
