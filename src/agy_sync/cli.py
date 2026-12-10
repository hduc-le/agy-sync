"""Command-line interface for agy-sync (dry-run by default)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agy_sync import __version__
from agy_sync.bundle import (
    ExportResult,
    ImportAction,
    ImportPlan,
    ImportResult,
    export_sessions,
    import_bundle,
    parse_workspace_mapping,
)
from agy_sync.discovery import (
    build_session_trees,
    detect_daemons,
    discover_projects,
    discover_store_sessions,
)
from agy_sync.mapper import SyncLedger
from agy_sync.models import (
    ActionKind,
    Direction,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncResult,
)
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
from agy_sync.transfer import parse_endpoint, transfer_sessions

_SUBCOMMANDS = frozenset(
    {"status", "projects", "plan", "sync", "tui", "export", "import", "transfer"}
)


def _add_path_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cli-dir",
        type=Path,
        default=None,
        help="Override Antigravity CLI directory (default: ~/.gemini/antigravity-cli)",
    )
    parser.add_argument(
        "--app-dir",
        "--desktop-dir",
        dest="app_dir",
        type=Path,
        default=None,
        help="Override Antigravity Desktop directory (default: ~/.gemini/antigravity)",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Override Antigravity config directory (default: ~/.gemini/config)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Override sync lineage ledger file (default: ~/.gemini/agy-sync/state.json)",
    )


def _add_plan_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-d",
        "--direction",
        choices=[d.value for d in Direction],
        default=Direction.BIDIRECTIONAL.value,
        help="Sync direction (default: both)",
    )
    parser.add_argument(
        "-s",
        "--session",
        action="append",
        default=None,
        dest="sessions",
        help="Filter to specific root conversation UUID (repeatable)",
    )
    parser.add_argument(
        "-p",
        "--project",
        default=None,
        help="Override target Desktop project ID or name for cli-to-desktop",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-sync up-to-date sessions or overwrite diverged mirrors",
    )
    parser.add_argument(
        "--as-new",
        action="store_true",
        help=(
            "Clone targeted --session(s) as brand-new standalone session(s) with fresh "
            "UUIDs (requires single --direction and --session; leaves ledger untouched)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-sync",
        description=(
            "Safe bidirectional conversation sync between Antigravity CLI and "
            "Antigravity Desktop. Dry-run is the default; pass 'sync --apply' to write."
        ),
    )
    parser.add_argument("--version", action="version", version=f"agy-sync {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    p_status = subparsers.add_parser(
        "status",
        help="Show store paths, daemon status, session counts, and ledger summary (read-only)",
    )
    _add_path_args(p_status)
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_projects = subparsers.add_parser(
        "projects",
        help="List discovered Desktop projects and workspace paths (read-only)",
    )
    _add_path_args(p_projects)
    p_projects.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_plan = subparsers.add_parser(
        "plan",
        help="Compute and display the sync plan with zero filesystem writes (read-only)",
    )
    _add_path_args(p_plan)
    _add_plan_args(p_plan)

    p_sync = subparsers.add_parser(
        "sync",
        help="Sync conversations (defaults to --dry-run unless --apply is explicitly passed)",
    )
    _add_path_args(p_sync)
    _add_plan_args(p_sync)
    mode_group = p_sync.add_mutually_exclusive_group()
    mode_group.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Plan only with zero filesystem writes (default when --apply is omitted)",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply planned changes to the target store(s)",
    )
    p_sync.add_argument(
        "--live-rpc",
        action="store_true",
        help="When Desktop daemon is running, register synced sessions via live RPC",
    )
    p_sync.add_argument(
        "--allow-live",
        action="store_true",
        help="Allow writing to CLI store even when a CLI daemon is detected",
    )
    p_sync.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip pre-write snapshots of target index databases and proto caches",
    )

    p_tui = subparsers.add_parser(
        "tui",
        help="Launch the interactive Terminal UI (dry-run by default)",
    )
    _add_path_args(p_tui)
    p_tui.add_argument(
        "-d",
        "--direction",
        choices=[d.value for d in Direction],
        default=Direction.BIDIRECTIONAL.value,
        help="Initial sync direction (default: both)",
    )
    p_tui.add_argument(
        "-p",
        "--project",
        default=None,
        help="Initial target Desktop project ID or name override for cli-to-desktop",
    )
    p_tui.add_argument(
        "--from",
        dest="remote_source",
        default=None,
        metavar="HOST:STORE",
        help="Optional initial remote transfer source endpoint (e.g. login:desktop)",
    )
    p_tui.add_argument(
        "--to",
        dest="remote_target",
        default=None,
        metavar="HOST:STORE",
        help="Optional initial remote transfer target endpoint (e.g. local:desktop)",
    )

    p_export = subparsers.add_parser(
        "export",
        help="Export conversations into a portable, checksummed .tar.gz bundle (read-only)",
    )
    _add_path_args(p_export)
    p_export.add_argument(
        "--from",
        dest="source_store",
        required=True,
        choices=[s.value for s in StoreKind],
        help="Source store to export from (cli or desktop)",
    )
    p_export.add_argument(
        "-s",
        "--session",
        action="append",
        default=None,
        dest="sessions",
        help="Root conversation UUID or unambiguous prefix to export (repeatable)",
    )
    p_export.add_argument(
        "--all",
        action="store_true",
        dest="export_all",
        help="Export all native root conversations in the source store",
    )
    p_export.add_argument(
        "--manifest-only",
        action="store_true",
        help="Export only manifest.json metadata (for fast dry-run planning without copying DBs)",
    )
    p_export.add_argument(
        "--no-subagents",
        action="store_true",
        help="Export only root session(s) without child subagent conversations",
    )
    p_export.add_argument(
        "-o",
        "--output",
        required=True,
        help="Output .tar.gz file path, or '-' to stream raw archive bytes to stdout",
    )
    p_export.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON summary (written to stderr when --output -)",
    )

    p_import = subparsers.add_parser(
        "import",
        help="Import a portable .tar.gz bundle into a local store (dry-run by default)",
    )
    _add_path_args(p_import)
    p_import.add_argument(
        "bundle",
        help="Input .tar.gz bundle path, or '-' to read from stdin",
    )
    p_import.add_argument(
        "--to",
        dest="target_store",
        required=True,
        choices=[s.value for s in StoreKind],
        help="Target store to import into (cli or desktop)",
    )
    p_import.add_argument(
        "-p",
        "--project",
        default=None,
        help="Override target Desktop project ID or name",
    )
    p_import.add_argument(
        "--map-workspace",
        action="append",
        default=None,
        dest="map_workspaces",
        metavar="OLD_PREFIX=NEW_PREFIX",
        help="Rewrite workspace path prefix on import (repeatable)",
    )
    p_import.add_argument(
        "--as-new",
        action="store_true",
        help="Import as brand-new standalone session(s) with fresh random UUIDv4s",
    )
    p_import.add_argument(
        "--force",
        action="store_true",
        help="Re-import up-to-date sessions or overwrite diverged local targets",
    )
    import_mode = p_import.add_mutually_exclusive_group()
    import_mode.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Validate and plan only with zero filesystem writes (default)",
    )
    import_mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply the planned import to the target store",
    )
    p_import.add_argument(
        "--live-rpc",
        action="store_true",
        help="When Desktop daemon is running, register imported sessions via live RPC",
    )
    p_import.add_argument(
        "--allow-live",
        action="store_true",
        help="Allow writing to CLI store even when a CLI daemon is detected",
    )
    p_import.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip pre-write snapshots of target index databases and proto caches",
    )
    p_import.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )

    p_transfer = subparsers.add_parser(
        "transfer",
        help="Stream conversations directly across machines over SSH (dry-run by default)",
    )
    _add_path_args(p_transfer)
    p_transfer.add_argument(
        "--from",
        dest="source_endpoint",
        required=True,
        metavar="HOST:STORE",
        help="Source endpoint <host>:<store> (e.g. local:cli, h2:cli, user@host:desktop)",
    )
    p_transfer.add_argument(
        "--to",
        dest="target_endpoint",
        required=True,
        metavar="HOST:STORE",
        help="Target endpoint <host>:<store> (e.g. local:desktop, h1:cli)",
    )
    p_transfer.add_argument(
        "-s",
        "--session",
        action="append",
        default=None,
        dest="sessions",
        help="Root conversation UUID or unambiguous prefix to transfer (repeatable)",
    )
    p_transfer.add_argument(
        "--all",
        action="store_true",
        dest="export_all",
        help="Transfer all native root conversations from the source endpoint",
    )
    p_transfer.add_argument(
        "--no-subagents",
        action="store_true",
        help="Transfer only root session(s) without child subagent conversations",
    )
    p_transfer.add_argument(
        "-p",
        "--project",
        default=None,
        help="Override target Desktop project ID or name",
    )
    p_transfer.add_argument(
        "--map-workspace",
        action="append",
        default=None,
        dest="map_workspaces",
        metavar="OLD_PREFIX=NEW_PREFIX",
        help="Rewrite workspace path prefix on target machine (repeatable)",
    )
    p_transfer.add_argument(
        "--as-new",
        action="store_true",
        help="Import on target as brand-new standalone session(s) with fresh random UUIDv4s",
    )
    p_transfer.add_argument(
        "--force",
        action="store_true",
        help="Re-import up-to-date sessions or overwrite diverged targets",
    )
    transfer_mode = p_transfer.add_mutually_exclusive_group()
    transfer_mode.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Stream and preview exact import plan on target with zero writes (default)",
    )
    transfer_mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply the transfer on the target machine",
    )
    p_transfer.add_argument(
        "--live-rpc",
        action="store_true",
        help="When target Desktop daemon is running, register imported sessions via live RPC",
    )
    p_transfer.add_argument(
        "--allow-live",
        action="store_true",
        help="Allow writing to target CLI store even when a CLI daemon is detected",
    )
    p_transfer.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip pre-write snapshots on the target store",
    )
    p_transfer.add_argument(
        "--remote-bin",
        default="agy-sync",
        help="Path or name of the agy-sync executable on remote SSH hosts (default: agy-sync)",
    )
    p_transfer.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )

    return parser


def _resolve_paths(args: argparse.Namespace) -> StorePaths:
    defaults = StorePaths.default()
    cli_dir = args.cli_dir.expanduser() if args.cli_dir is not None else defaults.cli_dir
    app_dir = args.app_dir.expanduser() if args.app_dir is not None else defaults.app_dir
    config_dir = (
        args.config_dir.expanduser() if args.config_dir is not None else defaults.config_dir
    )
    state_file = args.state_file.expanduser() if args.state_file is not None else None
    return StorePaths(
        cli_dir=cli_dir,
        app_dir=app_dir,
        config_dir=config_dir,
        state_file=state_file,
    )


def _serialize_action(action: SyncAction) -> dict[str, Any]:
    return {
        "kind": action.kind.value,
        "direction": action.direction.value,
        "source_store": action.source_store.value,
        "target_store": action.target_store.value,
        "source_session_id": action.source_session_id,
        "target_session_id": action.target_session_id,
        "title": action.title,
        "step_count": action.source_tree.root.step_count,
        "descendant_count": len(action.source_tree.descendants),
        "target_project_id": action.target_project_id,
        "target_project_name": action.target_project_name,
        "is_back_sync": action.is_back_sync,
        "is_clone": action.is_clone,
        "reason": action.reason,
        "warnings": list(action.warnings),
    }


def _serialize_plan(plan: SyncPlan) -> dict[str, Any]:
    return {
        "direction": plan.direction.value,
        "paths": {
            "cli_dir": str(plan.paths.cli_dir),
            "app_dir": str(plan.paths.app_dir),
            "config_dir": str(plan.paths.config_dir),
            "state_file": str(plan.paths.resolved_state_file()),
        },
        "daemons": {
            "cli_running": plan.daemon_status.cli_running,
            "desktop_running": plan.daemon_status.desktop_running,
        },
        "summary": {
            "create": plan.create_count,
            "update": plan.update_count,
            "up_to_date": plan.up_to_date_count,
            "conflict": plan.conflict_count,
            "skip": plan.skip_count,
            "total": len(plan.actions),
        },
        "warnings": list(plan.warnings),
        "actions": [_serialize_action(a) for a in plan.actions],
    }


def _serialize_result(result: SyncResult) -> dict[str, Any]:
    return {
        "dry_run": result.dry_run,
        "succeeded": result.succeeded,
        "blocked_reason": result.blocked_reason,
        "applied_count": result.applied_count,
        "failed_count": result.failed_count,
        "plan": _serialize_plan(result.plan),
        "outcomes": [
            {
                "source_session_id": o.action.source_session_id,
                "target_session_id": o.action.target_session_id,
                "kind": o.action.kind.value,
                "is_back_sync": o.action.is_back_sync,
                "is_clone": o.action.is_clone,
                "applied": o.applied,
                "success": o.success,
                "bytes_written": o.bytes_written,
                "error": o.error,
            }
            for o in result.outcomes
        ],
    }


def _format_title(title: str, max_len: int = 80) -> str:
    """Normalize whitespace and truncate long display titles with an ellipsis."""
    clean = " ".join(title.split())
    if len(clean) <= max_len:
        return clean
    return f"{clean[: max_len - 3].rstrip()}..."


def _print_plan(plan: SyncPlan, *, dry_run: bool) -> None:
    mode_label = "DRY-RUN (read-only, zero writes)" if dry_run else "APPLY"
    print(f"agy-sync [{mode_label}] direction={plan.direction.value}")
    print(
        f"Daemons: desktop={'running' if plan.daemon_status.desktop_running else 'stopped'}, "
        f"cli={'running' if plan.daemon_status.cli_running else 'stopped'}"
    )
    print(
        f"Summary: create={plan.create_count}, update={plan.update_count}, "
        f"up-to-date={plan.up_to_date_count}, conflict={plan.conflict_count}, "
        f"skip={plan.skip_count}"
    )

    for warning in plan.warnings:
        print(f"WARNING: {warning}")

    if not plan.actions:
        print("No sessions matched.")
        return

    print("")
    for action in plan.actions:
        arrow = (
            "CLI -> Desktop" if action.direction is Direction.CLI_TO_DESKTOP else "Desktop -> CLI"
        )
        tag = action.kind.value.upper()
        desc_str = (
            f" (+{len(action.source_tree.descendants)} subagents)"
            if action.source_tree.descendants
            else ""
        )
        proj_str = (
            f" project={action.target_project_name or action.target_project_id}"
            if action.target_project_id
            else ""
        )
        title_short = _format_title(action.title)
        src_short = action.source_session_id[:8]
        dst_short = action.target_session_id[:8]
        back_sync_str = " [back-sync]" if action.is_back_sync else ""
        clone_str = " [clone]" if action.is_clone else ""
        print(
            f"  [{tag:10s}] {arrow:14s} {src_short} -> {dst_short}{back_sync_str}{clone_str} "
            f"steps={action.source_tree.root.step_count}{desc_str}{proj_str} | {title_short}"
        )
        if (
            action.kind in (ActionKind.CONFLICT, ActionKind.SKIP)
            or (action.is_back_sync and action.needs_write)
            or action.warnings
        ):
            print(f"               reason: {action.reason}")
            for w in action.warnings:
                print(f"               warning: {w}")


def _cmd_status(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    cli_disc = discover_store_sessions(paths.cli_dir, StoreKind.CLI)
    desk_disc = discover_store_sessions(paths.app_dir, StoreKind.DESKTOP)
    cli_trees = build_session_trees(cli_disc)
    desk_trees = build_session_trees(desk_disc)
    daemons = detect_daemons(paths)
    projects = discover_projects(paths.config_dir)
    ledger = SyncLedger.load(paths.resolved_state_file())

    payload: dict[str, Any] = {
        "paths": {
            "cli_dir": str(paths.cli_dir),
            "app_dir": str(paths.app_dir),
            "config_dir": str(paths.config_dir),
            "state_file": str(paths.resolved_state_file()),
        },
        "daemons": {
            "cli_running": daemons.cli_running,
            "desktop_running": daemons.desktop_running,
            "cli_active_pids": [d.pid for d in daemons.active_daemons(StoreKind.CLI)],
            "desktop_active_pids": [d.pid for d in daemons.active_daemons(StoreKind.DESKTOP)],
        },
        "stores": {
            "cli": {
                "exists": paths.cli_dir.is_dir(),
                "root_sessions": len(cli_trees),
                "total_sessions": len(cli_disc.sessions),
                "legacy_pb_count": len(cli_disc.legacy_pb_ids),
            },
            "desktop": {
                "exists": paths.app_dir.is_dir(),
                "root_sessions": len(desk_trees),
                "total_sessions": len(desk_disc.sessions),
                "legacy_pb_count": len(desk_disc.legacy_pb_ids),
            },
        },
        "projects_count": len(projects),
        "ledger_records": ledger.record_count,
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print("agy-sync status (read-only)")
    print(
        f"  CLI store:     {paths.cli_dir} "
        f"(roots={len(cli_trees)}, total={len(cli_disc.sessions)}, "
        f"legacy_pb={len(cli_disc.legacy_pb_ids)})"
    )
    print(
        f"  Desktop store: {paths.app_dir} "
        f"(roots={len(desk_trees)}, total={len(desk_disc.sessions)}, "
        f"legacy_pb={len(desk_disc.legacy_pb_ids)})"
    )
    print(f"  Config dir:    {paths.config_dir} (projects={len(projects)})")
    print(f"  Ledger:        {paths.resolved_state_file()} (records={ledger.record_count})")
    print(
        f"  Daemons:       desktop={'running' if daemons.desktop_running else 'stopped'}, "
        f"cli={'running' if daemons.cli_running else 'stopped'}"
    )
    return 0


def _cmd_projects(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    projects = discover_projects(paths.config_dir)

    if args.as_json:
        out = [
            {
                "project_id": p.project_id,
                "name": p.name,
                "folder_uri": p.folder_uri,
                "folder_uris": list(p.folder_uris),
                "workspace_path": str(p.workspace_path) if p.workspace_path else None,
                "is_sentinel": p.is_sentinel,
                "is_sidecar": p.is_sidecar,
                "raw_source": p.raw_source,
            }
            for p in projects
        ]
        print(json.dumps(out, indent=2))
        return 0

    if not projects:
        print(f"No projects found in {paths.config_dir / 'projects'}")
        return 0

    for p in projects:
        kind = (
            "sentinel"
            if p.is_sentinel
            else ("sidecar" if p.is_sidecar else p.raw_source or "project")
        )
        ws = str(p.workspace_path) if p.workspace_path else "(no workspace path)"
        print(f"  {p.project_id:36s}  [{kind:19s}]  {p.name} -> {ws}")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    direction = Direction(args.direction)
    session_filter = set(args.sessions) if args.sessions else None
    try:
        plan = build_sync_plan(
            paths,
            direction,
            session_ids=session_filter,
            project_override=args.project,
            force=args.force,
            as_new=bool(args.as_new),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(_serialize_plan(plan), indent=2))
    else:
        _print_plan(plan, dry_run=True)
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    direction = Direction(args.direction)
    session_filter = set(args.sessions) if args.sessions else None
    dry_run = not bool(args.apply)

    try:
        plan = build_sync_plan(
            paths,
            direction,
            session_ids=session_filter,
            project_override=args.project,
            force=args.force,
            as_new=bool(args.as_new),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    result = execute_sync_plan(
        plan,
        dry_run=dry_run,
        live_rpc=bool(args.live_rpc),
        allow_live=bool(args.allow_live),
        backup=not bool(args.no_backup),
    )

    if args.as_json:
        print(json.dumps(_serialize_result(result), indent=2))
        return 0 if result.succeeded else 1

    _print_plan(plan, dry_run=dry_run)
    if dry_run:
        if plan.has_changes:
            print(
                "\nDry-run complete (zero files written). "
                "Re-run with 'agy-sync sync --apply' to execute."
            )
        else:
            print("\nDry-run complete. Nothing to sync.")
        return 0

    if result.blocked_reason:
        print(f"\nBLOCKED: {result.blocked_reason}", file=sys.stderr)
        return 1

    print(f"\nApplied: {result.applied_count} succeeded, {result.failed_count} failed.")
    for outcome in result.outcomes:
        if not outcome.success:
            print(
                f"  ERROR {outcome.action.source_session_id}: {outcome.error}",
                file=sys.stderr,
            )
    return 0 if result.succeeded else 1


def _serialize_export_result(result: ExportResult) -> dict[str, Any]:
    return {
        "source_host": result.source_host,
        "source_store": result.source_store.value,
        "output_path": result.output_path,
        "session_count": result.session_count,
        "total_nodes": result.total_nodes,
        "file_count": result.file_count,
        "bytes_written": result.bytes_written,
        "session_ids": list(result.session_ids),
    }


def _serialize_import_action(action: ImportAction) -> dict[str, Any]:
    return {
        "kind": action.kind.value,
        "source_host": action.source_host,
        "source_store": action.source_store.value,
        "target_store": action.target_store.value,
        "source_session_id": action.source_session_id,
        "target_session_id": action.target_session_id,
        "title": action.title,
        "step_count": action.source_tree.root.step_count,
        "descendant_count": len(action.source_tree.descendants),
        "workspace_uris": list(action.source_tree.root.workspace_uris),
        "target_project_id": action.target_project_id,
        "target_project_name": action.target_project_name,
        "is_clone": action.is_clone,
        "reason": action.reason,
        "warnings": list(action.warnings),
    }


def _serialize_import_plan(plan: ImportPlan) -> dict[str, Any]:
    return {
        "source_host": plan.source_host,
        "source_store": plan.source_store.value,
        "source_store_dir": plan.source_store_dir,
        "target_store": plan.target_store.value,
        "paths": {
            "cli_dir": str(plan.paths.cli_dir),
            "app_dir": str(plan.paths.app_dir),
            "config_dir": str(plan.paths.config_dir),
            "state_file": str(plan.paths.resolved_state_file()),
        },
        "daemons": {
            "cli_running": plan.daemon_status.cli_running,
            "desktop_running": plan.daemon_status.desktop_running,
        },
        "workspace_mappings": [
            {"old_prefix": old, "new_prefix": new} for old, new in plan.workspace_mappings
        ],
        "summary": {
            "create": plan.create_count,
            "update": plan.update_count,
            "up_to_date": plan.up_to_date_count,
            "conflict": plan.conflict_count,
            "skip": plan.skip_count,
            "total": len(plan.actions),
        },
        "warnings": list(plan.warnings),
        "actions": [_serialize_import_action(a) for a in plan.actions],
    }


def _serialize_import_result(result: ImportResult) -> dict[str, Any]:
    return {
        "dry_run": result.dry_run,
        "succeeded": result.succeeded,
        "blocked_reason": result.blocked_reason,
        "applied_count": result.applied_count,
        "failed_count": result.failed_count,
        "plan": _serialize_import_plan(result.plan),
        "outcomes": [
            {
                "source_session_id": o.action.source_session_id,
                "target_session_id": o.action.target_session_id,
                "kind": o.action.kind.value,
                "is_clone": o.action.is_clone,
                "applied": o.applied,
                "success": o.success,
                "bytes_written": o.bytes_written,
                "error": o.error,
            }
            for o in result.outcomes
        ],
    }


def _print_import_plan(plan: ImportPlan, *, dry_run: bool) -> None:
    mode_label = "DRY-RUN (read-only, zero writes)" if dry_run else "APPLY"
    print(
        f"agy-sync import [{mode_label}] "
        f"{plan.source_host}:{plan.source_store.value} -> local:{plan.target_store.value}"
    )
    print(
        f"Daemons: desktop={'running' if plan.daemon_status.desktop_running else 'stopped'}, "
        f"cli={'running' if plan.daemon_status.cli_running else 'stopped'}"
    )
    print(
        f"Summary: create={plan.create_count}, update={plan.update_count}, "
        f"up-to-date={plan.up_to_date_count}, conflict={plan.conflict_count}, "
        f"skip={plan.skip_count}"
    )

    for warning in plan.warnings:
        print(f"WARNING: {warning}")

    if not plan.actions:
        print("No sessions in bundle.")
        return

    print("")
    for action in plan.actions:
        route = f"{action.source_store.value} -> {action.target_store.value}"
        tag = action.kind.value.upper()
        desc_str = (
            f" (+{len(action.source_tree.descendants)} subagents)"
            if action.source_tree.descendants
            else ""
        )
        proj_str = (
            f" project={action.target_project_name or action.target_project_id}"
            if action.target_project_id
            else ""
        )
        title_short = _format_title(action.title)
        src_short = action.source_session_id[:8]
        dst_short = action.target_session_id[:8]
        clone_str = " [clone]" if action.is_clone else ""
        print(
            f"  [{tag:10s}] {route:14s} {src_short} -> {dst_short}{clone_str} "
            f"steps={action.source_tree.root.step_count}{desc_str}{proj_str} | {title_short}"
        )
        if action.kind in (ActionKind.CONFLICT, ActionKind.SKIP) or action.warnings:
            print(f"               reason: {action.reason}")
            for w in action.warnings:
                print(f"               warning: {w}")


def _render_import_result(result: ImportResult, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(_serialize_import_result(result), indent=2))
        return 0 if result.succeeded else 1

    _print_import_plan(result.plan, dry_run=result.dry_run)
    if result.dry_run:
        if result.plan.has_changes:
            print(
                "\nDry-run complete (zero files written). "
                "Re-run with --apply to execute."
            )
        else:
            print("\nDry-run complete. Nothing to import.")
        return 0

    if result.blocked_reason:
        print(f"\nBLOCKED: {result.blocked_reason}", file=sys.stderr)
        return 1

    print(f"\nImported: {result.applied_count} succeeded, {result.failed_count} failed.")
    for outcome in result.outcomes:
        if not outcome.success:
            print(
                f"  ERROR {outcome.action.source_session_id}: {outcome.error}",
                file=sys.stderr,
            )
    return 0 if result.succeeded else 1


def _cmd_export(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    source_store = StoreKind(args.source_store)
    session_filter = set(args.sessions) if args.sessions else None
    result = export_sessions(
        paths,
        source_store,
        output_path=args.output,
        session_ids=session_filter,
        export_all=bool(args.export_all),
        manifest_only=bool(args.manifest_only),
        include_subagents=not bool(args.no_subagents),
    )

    streaming = str(args.output) == "-"
    status_stream = sys.stderr if streaming else sys.stdout

    if args.as_json:
        print(json.dumps(_serialize_export_result(result), indent=2), file=status_stream)
        return 0

    print(
        f"Exported {result.session_count} session(s) ({result.total_nodes} node(s), "
        f"{result.file_count} file(s), {result.bytes_written} bytes) "
        f"from {result.source_host}:{result.source_store.value} -> {result.output_path}",
        file=status_stream,
    )
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    target_store = StoreKind(args.target_store)
    dry_run = not bool(args.apply)
    workspace_mappings = [parse_workspace_mapping(spec) for spec in (args.map_workspaces or ())]

    result = import_bundle(
        args.bundle,
        paths,
        target_store,
        project_override=args.project,
        workspace_mappings=workspace_mappings,
        as_new=bool(args.as_new),
        force=bool(args.force),
        dry_run=dry_run,
        live_rpc=bool(args.live_rpc),
        allow_live=bool(args.allow_live),
        backup=not bool(args.no_backup),
    )
    return _render_import_result(result, as_json=bool(args.as_json))


def _cmd_transfer(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args)
    source = parse_endpoint(args.source_endpoint)
    target = parse_endpoint(args.target_endpoint)
    dry_run = not bool(args.apply)
    workspace_mappings = [parse_workspace_mapping(spec) for spec in (args.map_workspaces or ())]

    transfer_res = transfer_sessions(
        source,
        target,
        paths=paths,
        session_ids=args.sessions,
        export_all=bool(args.export_all),
        project_override=args.project,
        workspace_mappings=workspace_mappings,
        as_new=bool(args.as_new),
        force=bool(args.force),
        live_rpc=bool(args.live_rpc),
        allow_live=bool(args.allow_live),
        no_backup=bool(args.no_backup),
        remote_bin=args.remote_bin,
        dry_run=dry_run,
        as_json=bool(args.as_json),
        include_subagents=not bool(args.no_subagents),
    )

    if transfer_res.error:
        if transfer_res.stdout:
            sys.stdout.write(transfer_res.stdout)
        print(f"Error: {transfer_res.error}", file=sys.stderr)
        return transfer_res.returncode or 1

    if transfer_res.import_result is not None:
        return _render_import_result(transfer_res.import_result, as_json=bool(args.as_json))

    if transfer_res.stdout:
        sys.stdout.write(transfer_res.stdout)
    if transfer_res.stderr and not transfer_res.succeeded:
        sys.stderr.write(transfer_res.stderr)
    return transfer_res.returncode


def _cmd_tui(args: argparse.Namespace) -> int:
    from agy_sync.tui import run_tui

    paths = _resolve_paths(args)
    direction = Direction(args.direction)
    if bool(args.remote_source) != bool(args.remote_target):
        print("Error: --from and --to must both be specified for remote TUI mode", file=sys.stderr)
        return 2
    if args.remote_source and args.remote_target:
        return run_tui(
            paths,
            direction=direction,
            project_override=args.project,
            remote_source=parse_endpoint(args.remote_source),
            remote_target=parse_endpoint(args.remote_target),
        )
    return run_tui(paths, direction=direction, project_override=args.project)


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Route bare interactive runs to TUI, non-TTY bare runs to help, and flag shorthand to sync."""
    args_list = list(argv)
    if not args_list:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return ["tui"]
        return []
    first = args_list[0]
    if first in _SUBCOMMANDS or first in ("-h", "--help", "--version"):
        return args_list
    return ["sync", *args_list]


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    normalized = _normalize_argv(raw_argv)
    args = parser.parse_args(normalized)

    try:
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "projects":
            return _cmd_projects(args)
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "sync":
            return _cmd_sync(args)
        if args.command == "tui":
            return _cmd_tui(args)
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "import":
            return _cmd_import(args)
        if args.command == "transfer":
            return _cmd_transfer(args)
        parser.print_help()
        return 0
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
