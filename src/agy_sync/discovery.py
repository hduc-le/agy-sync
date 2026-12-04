"""Read-only discovery of projects, conversations, subagent trees, and running daemons."""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from agy_sync.models import (
    DaemonInfo,
    DaemonStatus,
    ProjectInfo,
    SessionSummary,
    SessionTree,
    StoreKind,
    StorePaths,
)
from agy_sync.protobuf import extract_metadata_parent_and_root
from agy_sync.sqlite_io import readonly_connection

SENTINEL_PROJECT_IDS = frozenset({"default-cli-project", "outside-of-project"})
_TITLE_PBTXT_RE = re.compile(r'title\s*:\s*"((?:[^"\\]|\\.)*)"')


@dataclass(frozen=True)
class StoreDiscovery:
    """Read-only snapshot of native sessions and parent edges in a single store."""

    store: StoreKind
    sessions: dict[str, SessionSummary]
    parent_edges: dict[str, str]
    legacy_pb_ids: tuple[str, ...] = ()


def file_uri_to_path(uri: str) -> Path | None:
    """Convert a file:// URI (or raw filesystem path) into a Path, or None if invalid."""
    raw = uri.strip()
    if not raw:
        return None
    if not raw.startswith("file://"):
        if raw.startswith("/") or (len(raw) >= 3 and raw[1] == ":" and raw[2] in ("/", "\\")):
            return Path(raw)
        return None

    parsed = urlparse(raw)
    if parsed.scheme != "file":
        return None
    path_str = unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        path_str = f"//{parsed.netloc}{path_str}"
    if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
        path_str = path_str[1:]
    if not path_str:
        return None
    return Path(path_str)


def normalize_path(path: Path) -> str:
    """Normalize a path for cross-platform segment-boundary comparison."""
    text = os.path.normpath(str(path)).replace("\\", "/")
    if len(text) > 1 and text.endswith("/"):
        text = text.rstrip("/")
    if sys.platform in ("darwin", "win32"):
        text = text.lower()
    return text


def is_path_within(candidate: Path, ancestor: Path) -> bool:
    """Return True if candidate equals ancestor or is nested inside it on a segment boundary."""
    cand = normalize_path(candidate)
    anc = normalize_path(ancestor)
    if cand == anc:
        return True
    if anc == "/":
        return cand.startswith("/")
    return cand.startswith(anc + "/")


def parse_timestamp_ms(value: str | int | float | None) -> int:
    """Convert an ISO/SQLite DATETIME string or numeric epoch into Unix milliseconds."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        num = int(value)
        return num * 1000 if 0 < num < 10_000_000_000 else num
    text = str(value).strip()
    if not text or text.startswith("0001"):
        return 0
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def parse_workspace_uris(raw: str | None) -> tuple[str, ...]:
    """Parse workspace_uris column (JSON array or delimited string) into a tuple of URIs."""
    if not raw:
        return ()
    text = raw.strip()
    if not text:
        return ()
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return tuple(str(item).strip() for item in loaded if str(item).strip())
        except json.JSONDecodeError:
            pass
    parts = [p.strip() for p in re.split(r"[\n,]+", text) if p.strip()]
    return tuple(parts)


def discover_projects(config_dir: Path) -> list[ProjectInfo]:
    """Discover all projects from <config_dir>/projects/*.json (strictly read-only)."""
    projects_dir = config_dir / "projects"
    if not projects_dir.is_dir():
        return []

    results: list[ProjectInfo] = []
    for json_path in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        project_id = str(data.get("id") or json_path.stem).strip()
        name = str(data.get("name") or project_id).strip()
        is_sentinel = project_id in SENTINEL_PROJECT_IDS
        is_sidecar = bool(data.get("sidecar"))

        folder_uris: list[str] = []
        raw_sources: list[str] = []
        resources_obj = data.get("projectResources")
        if isinstance(resources_obj, dict):
            resources = resources_obj.get("resources")
            if isinstance(resources, list):
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    direct_uri = res.get("folderUri")
                    if isinstance(direct_uri, str) and direct_uri.strip():
                        folder_uris.append(direct_uri.strip())
                        raw_sources.append("folderUri")
                    git_folder = res.get("gitFolder")
                    if isinstance(git_folder, dict):
                        git_uri = git_folder.get("folderUri")
                        if isinstance(git_uri, str) and git_uri.strip():
                            folder_uris.append(git_uri.strip())
                            raw_sources.append("gitFolder.folderUri")

        deduped_uris = tuple(dict.fromkeys(folder_uris))
        ws_paths = tuple(p for u in deduped_uris if (p := file_uri_to_path(u)) is not None)
        primary_uri = deduped_uris[0] if deduped_uris else ""
        primary_path = ws_paths[0] if ws_paths else None

        results.append(
            ProjectInfo(
                project_id=project_id,
                name=name,
                folder_uri=primary_uri,
                workspace_path=primary_path,
                folder_uris=deduped_uris,
                workspace_paths=ws_paths,
                is_sentinel=is_sentinel,
                is_sidecar=is_sidecar and not deduped_uris,
                raw_source=",".join(dict.fromkeys(raw_sources))
                or ("sidecar" if is_sidecar else ""),
            )
        )

    return results


def resolve_desktop_project(
    workspace_uris: tuple[str, ...],
    projects: list[ProjectInfo],
    *,
    override: str | None = None,
) -> tuple[str, str, str]:
    """Resolve target Desktop (project_id, project_name, folder_uri) for a CLI session.

    Uses exact normalized path match first, then longest-prefix segment-boundary
    ancestor match, falling back to 'outside-of-project'.
    """
    if override is not None:
        key = override.strip()
        exact_id = [p for p in projects if p.project_id == key]
        if len(exact_id) == 1:
            p = exact_id[0]
            return p.project_id, p.name, p.folder_uri
        by_name = [p for p in projects if p.name.lower() == key.lower()]
        if len(by_name) == 1:
            p = by_name[0]
            return p.project_id, p.name, p.folder_uri
        if len(by_name) > 1:
            ids = ", ".join(p.project_id for p in by_name)
            raise ValueError(f"Ambiguous project name '{override}'; matches IDs: {ids}")
        if key == "outside-of-project":
            return "outside-of-project", "Outside of Project", ""
        raise ValueError(f"Unknown Desktop project: '{override}'")

    session_paths = [p for uri in workspace_uris if (p := file_uri_to_path(uri)) is not None]
    candidates = [p for p in projects if not p.is_sentinel and p.workspace_paths]

    if session_paths and candidates:
        for sp in session_paths:
            sp_norm = normalize_path(sp)
            for proj in candidates:
                for uri, pp in zip(proj.folder_uris, proj.workspace_paths, strict=False):
                    if normalize_path(pp) == sp_norm:
                        return proj.project_id, proj.name, uri

        best: tuple[int, ProjectInfo, str] | None = None
        for sp in session_paths:
            for proj in candidates:
                for uri, pp in zip(proj.folder_uris, proj.workspace_paths, strict=False):
                    if is_path_within(sp, pp):
                        score = len(normalize_path(pp))
                        if best is None or score > best[0]:
                            best = (score, proj, uri)
        if best is not None:
            _, proj, uri = best
            return proj.project_id, proj.name, uri

    outside = next((p for p in projects if p.project_id == "outside-of-project"), None)
    if outside is not None:
        return outside.project_id, outside.name, outside.folder_uri
    return "outside-of-project", "Outside of Project", ""


def _read_title_from_annotations(store_dir: Path, cid: str) -> str:
    pbtxt = store_dir / "annotations" / f"{cid}.pbtxt"
    if not pbtxt.is_file():
        return ""
    try:
        content = pbtxt.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    match = _TITLE_PBTXT_RE.search(content)
    if not match:
        return ""
    raw = match.group(1)
    try:
        return bytes(raw, "utf-8").decode("unicode_escape")
    except UnicodeDecodeError:
        return raw


def _inspect_conv_db_fallback(
    db_path: Path,
    store_dir: Path,
    store: StoreKind,
) -> tuple[SessionSummary | None, str | None]:
    """Read minimal metadata directly from conversations/<cid>.db if absent from summaries DB."""
    cid = db_path.stem
    try:
        stat = db_path.stat()
    except OSError:
        return None, None

    parent_id: str | None = None
    step_count = 0
    source_int = store.trajectory_source_int
    try:
        with readonly_connection(db_path) as conn:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "steps" in tables:
                row = conn.execute("SELECT COUNT(*) FROM steps").fetchone()
                step_count = int(row[0]) if row else 0
            if "trajectory_meta" in tables:
                row = conn.execute("SELECT source FROM trajectory_meta LIMIT 1").fetchone()
                if row and row[0] is not None:
                    source_int = int(row[0])
            if "trajectory_metadata_blob" in tables:
                row = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
                if row and isinstance(row[0], bytes):
                    parent_id, _ = extract_metadata_parent_and_root(row[0])
    except sqlite3.Error:
        return None, None

    title = _read_title_from_annotations(store_dir, cid)
    if step_count == 0 and not title:
        return None, None

    mtime_ms = stat.st_mtime_ns // 1_000_000
    mtime_iso = datetime.fromtimestamp(mtime_ms / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S.%f+00:00"
    )
    summary = SessionSummary(
        session_id=cid,
        store=store,
        title=title,
        project_id="default-cli-project" if store is StoreKind.CLI else "outside-of-project",
        workspace_uris=(),
        source=source_int,
        step_count=step_count,
        last_modified_ms=mtime_ms,
        created_ms=mtime_ms,
        app_data_dir=store.app_data_dir,
        parent_conversation_id=parent_id,
        raw_summary=None,
        db_path=db_path,
        db_mtime_ns=stat.st_mtime_ns,
        is_subagent=bool(parent_id),
        last_modified_time=mtime_iso,
        last_user_input_time=mtime_iso,
        status="CASCADE_RUN_STATUS_IDLE",
        nesting_depth=1 if parent_id else 0,
        extra={"from_db_fallback": True},
    )
    return summary, parent_id


def discover_store_sessions(store_dir: Path, store: StoreKind) -> StoreDiscovery:
    """Discover all native sessions and parent edges in a store (strictly read-only)."""
    conv_dir = store_dir / "conversations"
    db_files: dict[str, Path] = {}
    legacy_pb_ids: list[str] = []

    if conv_dir.is_dir():
        for entry in sorted(conv_dir.iterdir()):
            if not entry.is_file():
                continue
            if entry.suffix == ".db":
                db_files[entry.stem] = entry
        for entry in sorted(conv_dir.iterdir()):
            if entry.is_file() and entry.suffix == ".pb" and entry.stem not in db_files:
                legacy_pb_ids.append(entry.stem)

    sessions: dict[str, SessionSummary] = {}
    excluded_cids: set[str] = set()
    parent_edges: dict[str, str] = {}
    summary_db = store_dir / "conversation_summaries.db"

    if summary_db.is_file():
        try:
            with readonly_connection(summary_db) as conn:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "conversation_summaries" in tables:
                    cols = {
                        str(r[1])
                        for r in conn.execute(
                            "PRAGMA table_info(conversation_summaries)"
                        ).fetchall()
                    }
                    rows = conn.execute("SELECT * FROM conversation_summaries").fetchall()
                    for row in rows:
                        cid = str(row["conversation_id"])
                        db_path = db_files.get(cid)
                        if db_path is None:
                            continue

                        row_source = (
                            str(row["source"]) if "source" in cols and row["source"] else ""
                        )
                        row_app_dir = (
                            str(row["app_data_dir"])
                            if "app_data_dir" in cols and row["app_data_dir"]
                            else ""
                        )

                        if (
                            store is StoreKind.DESKTOP
                            and row_source == "CORTEX_TRAJECTORY_SOURCE_CLI"
                        ):
                            excluded_cids.add(cid)
                            continue
                        if store is StoreKind.CLI and row_app_dir == "antigravity":
                            excluded_cids.add(cid)
                            continue

                        title = str(row["title"]) if "title" in cols and row["title"] else ""
                        preview = (
                            str(row["preview"]) if "preview" in cols and row["preview"] else ""
                        )
                        step_count = (
                            int(row["step_count"])
                            if "step_count" in cols and row["step_count"] is not None
                            else 0
                        )
                        last_mod_str = (
                            str(row["last_modified_time"])
                            if "last_modified_time" in cols and row["last_modified_time"]
                            else ""
                        )
                        if last_mod_str.startswith("0001"):
                            excluded_cids.add(cid)
                            continue
                        if step_count == 0 and not title.strip() and not preview.strip():
                            excluded_cids.add(cid)
                            continue

                        parent_cid = (
                            str(row["parent_conversation_id"]).strip()
                            if "parent_conversation_id" in cols and row["parent_conversation_id"]
                            else ""
                        )
                        nesting_depth = (
                            int(row["nesting_depth"])
                            if "nesting_depth" in cols and row["nesting_depth"] is not None
                            else 0
                        )
                        if parent_cid:
                            parent_edges[cid] = parent_cid

                        stat_mtime_ns = db_path.stat().st_mtime_ns
                        last_mod_ms = parse_timestamp_ms(last_mod_str) or (
                            stat_mtime_ns // 1_000_000
                        )
                        last_user_str = (
                            str(row["last_user_input_time"])
                            if "last_user_input_time" in cols and row["last_user_input_time"]
                            else last_mod_str
                        )
                        raw_summary = (
                            bytes(row["raw_summary"])
                            if "raw_summary" in cols
                            and isinstance(row["raw_summary"], (bytes, bytearray))
                            else None
                        )

                        sessions[cid] = SessionSummary(
                            session_id=cid,
                            store=store,
                            title=title,
                            project_id=str(row["project_id"])
                            if "project_id" in cols and row["project_id"]
                            else "",
                            workspace_uris=parse_workspace_uris(
                                str(row["workspace_uris"])
                                if "workspace_uris" in cols and row["workspace_uris"]
                                else ""
                            ),
                            source=store.trajectory_source_int,
                            step_count=step_count,
                            last_modified_ms=last_mod_ms,
                            created_ms=parse_timestamp_ms(last_user_str) or last_mod_ms,
                            app_data_dir=row_app_dir or store.app_data_dir,
                            parent_conversation_id=parent_cid or None,
                            raw_summary=raw_summary,
                            db_path=db_path,
                            db_mtime_ns=stat_mtime_ns,
                            is_subagent=bool(parent_cid) or nesting_depth > 0,
                            preview=preview,
                            last_modified_time=last_mod_str,
                            last_user_input_time=last_user_str,
                            last_user_input_step_index=(
                                int(row["last_user_input_step_index"])
                                if "last_user_input_step_index" in cols
                                and row["last_user_input_step_index"] is not None
                                else -1
                            ),
                            status=str(row["status"]) if "status" in cols and row["status"] else "",
                            agent_name=str(row["agent_name"])
                            if "agent_name" in cols and row["agent_name"]
                            else "",
                            nesting_depth=nesting_depth,
                            battle_id=str(row["battle_id"])
                            if "battle_id" in cols and row["battle_id"]
                            else "",
                            winning_conversation_id=(
                                str(row["winning_conversation_id"])
                                if "winning_conversation_id" in cols
                                and row["winning_conversation_id"]
                                else ""
                            ),
                            not_fully_idle=bool(row["not_fully_idle"])
                            if "not_fully_idle" in cols
                            else False,
                            killed=bool(row["killed"]) if "killed" in cols else False,
                            group_id=str(row["group_id"])
                            if "group_id" in cols and row["group_id"]
                            else "",
                            summary_source_str=row_source,
                        )

                if "conversation_parents" in tables:
                    for row in conn.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents"
                    ).fetchall():
                        child_id = str(row["conversation_id"]).strip()
                        parent_id = str(row["parent_id"]).strip()
                        if child_id and parent_id and child_id in db_files:
                            parent_edges.setdefault(child_id, parent_id)
        except sqlite3.Error:
            pass

    for cid, db_path in db_files.items():
        if cid in sessions or cid in excluded_cids:
            continue
        fallback, parent_id = _inspect_conv_db_fallback(db_path, store_dir, store)
        if fallback is not None:
            sessions[cid] = fallback
            if parent_id:
                parent_edges.setdefault(cid, parent_id)

    for child_id, parent_id in list(parent_edges.items()):
        if child_id in sessions and (
            not sessions[child_id].is_subagent or not sessions[child_id].parent_conversation_id
        ):
            s = sessions[child_id]
            sessions[child_id] = SessionSummary(
                session_id=s.session_id,
                store=s.store,
                title=s.title,
                project_id=s.project_id,
                workspace_uris=s.workspace_uris,
                source=s.source,
                step_count=s.step_count,
                last_modified_ms=s.last_modified_ms,
                created_ms=s.created_ms,
                app_data_dir=s.app_data_dir,
                parent_conversation_id=parent_id,
                raw_summary=s.raw_summary,
                db_path=s.db_path,
                db_mtime_ns=s.db_mtime_ns,
                is_subagent=True,
                preview=s.preview,
                last_modified_time=s.last_modified_time,
                last_user_input_time=s.last_user_input_time,
                last_user_input_step_index=s.last_user_input_step_index,
                status=s.status,
                agent_name=s.agent_name,
                nesting_depth=max(1, s.nesting_depth),
                battle_id=s.battle_id,
                winning_conversation_id=s.winning_conversation_id,
                not_fully_idle=s.not_fully_idle,
                killed=s.killed,
                group_id=s.group_id,
                summary_source_str=s.summary_source_str,
                extra=s.extra,
            )

    return StoreDiscovery(
        store=store,
        sessions=sessions,
        parent_edges=parent_edges,
        legacy_pb_ids=tuple(legacy_pb_ids),
    )


def build_session_trees(discovery: StoreDiscovery) -> list[SessionTree]:
    """Build recursive, cycle-safe SessionTree objects in parent-before-child BFS order."""
    children_by_parent: dict[str, list[str]] = {}
    valid_parent_of: dict[str, str] = {}

    for child_id, parent_id in discovery.parent_edges.items():
        if (
            child_id in discovery.sessions
            and parent_id in discovery.sessions
            and child_id != parent_id
        ):
            valid_parent_of[child_id] = parent_id
            children_by_parent.setdefault(parent_id, []).append(child_id)

    for child_list in children_by_parent.values():
        child_list.sort()

    roots = [
        s
        for cid, s in discovery.sessions.items()
        if cid not in valid_parent_of and not s.is_subagent and s.nesting_depth == 0
    ]
    roots.sort(key=lambda s: (-s.last_modified_ms, s.session_id))

    trees: list[SessionTree] = []
    for root in roots:
        visited: set[str] = {root.session_id}
        queue: deque[str] = deque([root.session_id])
        descendants: list[SessionSummary] = []
        edges: list[tuple[str, str]] = []

        while queue:
            current = queue.popleft()
            for child_id in children_by_parent.get(current, ()):
                if child_id in visited:
                    continue
                visited.add(child_id)
                descendants.append(discovery.sessions[child_id])
                edges.append((child_id, current))
                queue.append(child_id)

        trees.append(
            SessionTree(
                root=root,
                descendants=tuple(descendants),
                parent_edges=tuple(edges),
            )
        )

    return trees


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _get_process_name(pid: int) -> str:
    if sys.platform == "win32":
        return ""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return Path(proc.stdout.strip()).name if proc.stdout.strip() else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_tcp_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _scan_store_daemons(store_dir: Path, store: StoreKind) -> tuple[DaemonInfo, ...]:
    daemon_dir = store_dir / "daemon"
    if not daemon_dir.is_dir():
        return ()

    hub_files = sorted(
        [*daemon_dir.glob("hub_*.json"), *daemon_dir.glob("ls_*.json")],
        key=lambda p: p.stat().st_mtime_ns if p.exists() else 0,
        reverse=True,
    )

    infos: list[DaemonInfo] = []
    for hub_file in hub_files:
        try:
            data = json.loads(hub_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        pid_raw = data.get("pid")
        pid = int(pid_raw) if isinstance(pid_raw, int) else None
        http_port_raw = data.get("httpPort")
        http_port = int(http_port_raw) if isinstance(http_port_raw, int) else None
        https_port_raw = data.get("httpsPort")
        https_port = int(https_port_raw) if isinstance(https_port_raw, int) else None
        csrf_token = str(data.get("csrfToken") or "")
        ls_version = str(data.get("lsVersion") or "")

        pid_alive = _is_pid_alive(pid) if pid is not None else False
        proc_name = _get_process_name(pid) if pid_alive and pid is not None else ""

        alive = pid_alive
        if (
            store is StoreKind.DESKTOP
            and alive
            and (
                proc_name.lower() in ("agy", "agy.exe")
                or (http_port is not None and not _is_tcp_port_open(http_port))
            )
        ):
            alive = False

        infos.append(
            DaemonInfo(
                store=store,
                hub_file=hub_file,
                pid=pid,
                alive=alive,
                port=http_port,
                https_port=https_port,
                csrf_token=csrf_token,
                ls_version=ls_version,
                process_name=proc_name,
            )
        )

    return tuple(infos)


def detect_daemons(paths: StorePaths) -> DaemonStatus:
    """Detect running CLI and Desktop Antigravity daemons (strictly read-only)."""
    return DaemonStatus(
        cli_daemons=_scan_store_daemons(paths.cli_dir, StoreKind.CLI),
        desktop_daemons=_scan_store_daemons(paths.app_dir, StoreKind.DESKTOP),
    )
