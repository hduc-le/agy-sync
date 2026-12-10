"""Cross-platform interactive Terminal UI runtime for agy-sync (Python stdlib only)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from agy_sync.bundle import ImportPlan
from agy_sync.discovery import discover_projects
from agy_sync.models import (
    ActionKind,
    ActionOutcome,
    DaemonInfo,
    DaemonStatus,
    Direction,
    SessionSummary,
    SessionTree,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncProgress,
    SyncResult,
)
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
from agy_sync.transfer import (
    TransferEndpoint,
    discover_ssh_hosts,
    transfer_sessions,
)
from agy_sync.tui_render import render_screen
from agy_sync.tui_state import (
    TuiMode,
    TuiState,
    action_key,
    filter_plan_for_keys,
    handle_key,
)

_ALT_SCREEN_ENTER = "\033[?1049h\033[?25l\033[2J\033[H"
_ALT_SCREEN_EXIT = "\033[?25h\033[?1049l"

_ESCAPE_MAP: dict[bytes, str] = {
    b"\x1b[A": "UP",
    b"\x1bOA": "UP",
    b"\x1b[B": "DOWN",
    b"\x1bOB": "DOWN",
    b"\x1b[C": "RIGHT",
    b"\x1bOC": "RIGHT",
    b"\x1b[D": "LEFT",
    b"\x1bOD": "LEFT",
    b"\x1b[H": "HOME",
    b"\x1bOH": "HOME",
    b"\x1b[1~": "HOME",
    b"\x1b[7~": "HOME",
    b"\x1b[F": "END",
    b"\x1bOF": "END",
    b"\x1b[4~": "END",
    b"\x1b[8~": "END",
    b"\x1b[5~": "PAGE_UP",
    b"\x1b[6~": "PAGE_DOWN",
    b"\x1b[3~": "DELETE",
    b"\x1b[Z": "TAB",
}


def decode_escape_sequence(seq: bytes) -> str:
    """Decode raw terminal input bytes into a canonical key name for handle_key()."""
    if not seq:
        return ""
    if seq in _ESCAPE_MAP:
        return _ESCAPE_MAP[seq]
    if seq == b"\x1b":
        return "ESC"
    if seq.startswith(b"\x1b"):
        if seq.endswith(b"A"):
            return "UP"
        if seq.endswith(b"B"):
            return "DOWN"
        if seq.endswith(b"C"):
            return "RIGHT"
        if seq.endswith(b"D"):
            return "LEFT"
        if seq.endswith(b"H"):
            return "HOME"
        if seq.endswith(b"F"):
            return "END"
        return ""

    if seq in (b"\r", b"\n"):
        return "ENTER"
    if seq in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    if seq == b"\t":
        return "TAB"
    if seq == b"\x03":
        return "CTRL_C"
    if seq == b"\x0c":
        return "CTRL_L"
    if seq == b"\x15":
        return "CTRL_U"
    if seq == b" ":
        return "SPACE"

    try:
        text = seq.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if len(text) == 1 and text.isprintable():
        return text
    return ""


def _import_plan_to_sync_plan(
    import_plan: ImportPlan,
    paths: StorePaths,
    direction: Direction,
) -> SyncPlan:
    actions = tuple(
        SyncAction(
            kind=a.kind,
            direction=direction,
            source_store=a.source_store,
            target_store=a.target_store,
            source_session_id=a.source_session_id,
            target_session_id=a.target_session_id,
            title=a.title,
            reason=a.reason,
            source_tree=a.source_tree,
            id_map=a.id_map,
            target_project_id=a.target_project_id,
            target_project_name=a.target_project_name,
            target_folder_uri=a.target_folder_uri,
            warnings=a.warnings,
            is_back_sync=False,
            is_clone=a.is_clone,
        )
        for a in import_plan.actions
    )
    return SyncPlan(
        direction=direction,
        paths=paths,
        daemon_status=import_plan.daemon_status,
        actions=actions,
        warnings=import_plan.warnings,
    )


def _json_plan_to_sync_plan(
    payload: dict[str, Any],
    *,
    paths: StorePaths,
    source: TransferEndpoint,
    target: TransferEndpoint,
    direction: Direction,
) -> SyncPlan:
    raw_plan = payload.get("plan")
    plan_obj: dict[str, Any] = raw_plan if isinstance(raw_plan, dict) else payload
    raw_daemons = plan_obj.get("daemons")
    daemons_obj: dict[str, Any] = raw_daemons if isinstance(raw_daemons, dict) else {}
    cli_running = bool(daemons_obj.get("cli_running", False))
    desk_running = bool(daemons_obj.get("desktop_running", False))
    dummy_hub = paths.app_dir / "daemon" / "remote.json"
    daemon_status = DaemonStatus(
        cli_daemons=(
            (DaemonInfo(store=StoreKind.CLI, hub_file=dummy_hub, pid=1, alive=True),)
            if cli_running
            else ()
        ),
        desktop_daemons=(
            (DaemonInfo(store=StoreKind.DESKTOP, hub_file=dummy_hub, pid=1, alive=True),)
            if desk_running
            else ()
        ),
    )

    actions: list[SyncAction] = []
    for raw_act in plan_obj.get("actions") or ():
        if not isinstance(raw_act, dict):
            continue
        src_cid = str(raw_act.get("source_session_id") or "")
        dst_cid = str(raw_act.get("target_session_id") or "")
        title = str(raw_act.get("title") or src_cid)
        step_count = int(raw_act.get("step_count") or 0)
        desc_count = int(raw_act.get("descendant_count") or 0)
        root_summary = SessionSummary(
            session_id=src_cid,
            store=source.store,
            title=title,
            project_id=str(raw_act.get("target_project_id") or ""),
            workspace_uris=(),
            source=source.store.trajectory_source_int,
            step_count=step_count,
            last_modified_ms=0,
            created_ms=0,
            app_data_dir=source.store.app_data_dir,
        )
        desc_placeholders = tuple(
            SessionSummary(
                session_id=f"{src_cid}:sub:{i}",
                store=source.store,
                title="",
                project_id="",
                workspace_uris=(),
                source=source.store.trajectory_source_int,
                step_count=0,
                last_modified_ms=0,
                created_ms=0,
                app_data_dir=source.store.app_data_dir,
                is_subagent=True,
            )
            for i in range(desc_count)
        )
        tree = SessionTree(root=root_summary, descendants=desc_placeholders)
        kind_raw = str(raw_act.get("kind") or "create")
        try:
            kind = ActionKind(kind_raw)
        except ValueError:
            kind = ActionKind.CREATE
        actions.append(
            SyncAction(
                kind=kind,
                direction=direction,
                source_store=source.store,
                target_store=target.store,
                source_session_id=src_cid,
                target_session_id=dst_cid,
                title=title,
                reason=str(raw_act.get("reason") or ""),
                source_tree=tree,
                id_map={src_cid: dst_cid} if src_cid and dst_cid else {},
                target_project_id=str(raw_act.get("target_project_id") or ""),
                target_project_name=str(raw_act.get("target_project_name") or ""),
                warnings=tuple(str(w) for w in (raw_act.get("warnings") or ())),
                is_back_sync=False,
                is_clone=bool(raw_act.get("is_clone", False)),
            )
        )

    warnings = tuple(str(w) for w in (plan_obj.get("warnings") or ()))
    return SyncPlan(
        direction=direction,
        paths=paths,
        daemon_status=daemon_status,
        actions=tuple(actions),
        warnings=warnings,
    )


def load_remote_tui_plan(
    paths: StorePaths,
    source: TransferEndpoint,
    target: TransferEndpoint,
    *,
    project_override: str | None = None,
    force: bool = False,
    include_subagents: bool = True,
) -> SyncPlan:
    """Load a dry-run remote transfer plan via fast --manifest-only streaming."""
    direction = (
        Direction.CLI_TO_DESKTOP if target.store is StoreKind.DESKTOP else Direction.DESKTOP_TO_CLI
    )
    res = transfer_sessions(
        source,
        target,
        paths=paths,
        export_all=True,
        project_override=project_override,
        force=force,
        dry_run=True,
        as_json=True,
        include_subagents=include_subagents,
    )
    if res.error:
        raise RuntimeError(res.error)
    if res.import_result is not None:
        return _import_plan_to_sync_plan(res.import_result.plan, paths, direction)
    if res.stdout.strip():
        payload = json.loads(res.stdout)
        if isinstance(payload, dict):
            return _json_plan_to_sync_plan(
                payload,
                paths=paths,
                source=source,
                target=target,
                direction=direction,
            )
    raise RuntimeError(
        res.stderr.strip()
        or f"Remote dry-run returned no plan from {source.label} -> {target.label}"
    )


def load_tui_state(
    paths: StorePaths,
    *,
    direction: Direction = Direction.BIDIRECTIONAL,
    project_override: str | None = None,
    remote_source: TransferEndpoint | None = None,
    remote_target: TransferEndpoint | None = None,
) -> TuiState:
    """Load initial read-only TUI state from local or remote stores with zero writes."""
    projects = tuple(discover_projects(paths.config_dir))
    ssh_hosts = tuple(discover_ssh_hosts())
    if remote_source is not None and remote_target is not None:
        plan = load_remote_tui_plan(
            paths,
            remote_source,
            remote_target,
            project_override=project_override,
        )
        return TuiState(
            paths=paths,
            projects=projects,
            plan=plan,
            direction=plan.direction,
            project_override=project_override,
            remote_source=remote_source,
            remote_target=remote_target,
            ssh_hosts=ssh_hosts,
            status_banner=f"Connected: {remote_source.label} → {remote_target.label}",
        )
    plan = build_sync_plan(
        paths,
        direction,
        project_override=project_override,
    )
    return TuiState(
        paths=paths,
        projects=projects,
        plan=plan,
        direction=direction,
        project_override=project_override,
        ssh_hosts=ssh_hosts,
    )


def build_execution_plan(
    state: TuiState,
    *,
    force: bool = False,
    as_new: bool = False,
) -> SyncPlan:
    """Build a fresh SyncPlan strictly filtered to the user's exact targeted actions.

    Actions already classified as ActionKind.SKIP in the current plan are never
    promoted into writable actions (even when force=True), keeping execution
    strictly consistent with TuiState.effective_writable_actions(). When as_new=True,
    every non-legacy targeted action is planned as a standalone clone with fresh UUIDs.
    """
    targets = state.target_actions()
    if not targets:
        return filter_plan_for_keys(state.plan, set())

    if as_new:
        clone_targets = [a for a in targets if a.id_map]
        if not clone_targets:
            return filter_plan_for_keys(state.plan, set())
        grouped: dict[Direction, list[SyncAction]] = {}
        for target in clone_targets:
            grouped.setdefault(target.direction, []).append(target)

        clone_by_key: dict[tuple[str, str], SyncAction] = {}
        latest_daemon = state.plan.daemon_status
        for single_dir, dir_targets in grouped.items():
            fresh_clone_plan = build_sync_plan(
                state.paths,
                single_dir,
                session_ids={a.source_session_id for a in dir_targets},
                project_override=state.project_override,
                as_new=True,
            )
            latest_daemon = fresh_clone_plan.daemon_status
            for act in fresh_clone_plan.actions:
                clone_by_key[action_key(act)] = act

        ordered_clones = [
            clone_by_key[action_key(t)] for t in clone_targets if action_key(t) in clone_by_key
        ]
        clone_warnings: list[str] = []
        if latest_daemon.desktop_running and any(
            a.needs_write and a.target_store is StoreKind.DESKTOP for a in ordered_clones
        ):
            clone_warnings.append(
                "Desktop daemon is running; direct writes will be blocked unless --live-rpc is used"
            )
        if latest_daemon.cli_running and any(
            a.needs_write and a.target_store is StoreKind.CLI for a in ordered_clones
        ):
            clone_warnings.append(
                "CLI daemon is running; direct writes will be blocked unless --allow-live is used"
            )
        return SyncPlan(
            direction=state.direction,
            paths=state.paths,
            daemon_status=latest_daemon,
            actions=tuple(ordered_clones),
            warnings=tuple(clone_warnings),
        )

    skip_by_key = {action_key(a): a for a in targets if a.kind is ActionKind.SKIP}
    eligible_targets = [a for a in targets if a.kind is not ActionKind.SKIP]
    eligible_keys = {action_key(a) for a in eligible_targets}

    if not eligible_keys:
        return SyncPlan(
            direction=state.plan.direction,
            paths=state.plan.paths,
            daemon_status=state.plan.daemon_status,
            actions=tuple(targets),
            warnings=(),
        )

    eligible_sids = {a.source_session_id for a in eligible_targets}
    fresh_plan = build_sync_plan(
        state.paths,
        state.direction,
        session_ids=eligible_sids,
        project_override=state.project_override,
        force=force,
    )
    filtered_fresh = filter_plan_for_keys(fresh_plan, eligible_keys)
    fresh_by_key = {action_key(a): a for a in filtered_fresh.actions}

    ordered_actions: list[SyncAction] = []
    for target in targets:
        key = action_key(target)
        if key in skip_by_key:
            ordered_actions.append(skip_by_key[key])
        elif key in fresh_by_key:
            ordered_actions.append(fresh_by_key[key])

    warnings: list[str] = []
    if filtered_fresh.daemon_status.desktop_running and any(
        a.needs_write and a.target_store is StoreKind.DESKTOP for a in ordered_actions
    ):
        warnings.append(
            "Desktop daemon is running; direct writes will be blocked unless --live-rpc is used"
        )
    if filtered_fresh.daemon_status.cli_running and any(
        a.needs_write and a.target_store is StoreKind.CLI for a in ordered_actions
    ):
        warnings.append(
            "CLI daemon is running; direct writes will be blocked unless --allow-live is used"
        )

    return SyncPlan(
        direction=filtered_fresh.direction,
        paths=filtered_fresh.paths,
        daemon_status=filtered_fresh.daemon_status,
        actions=tuple(ordered_actions),
        warnings=tuple(warnings),
    )


def perform_tui_command(
    state: TuiState,
    command: str,
    *,
    on_render: Callable[[TuiState], None] | None = None,
) -> bool:
    """Execute a high-level command emitted by handle_key(). Returns False to quit."""
    if command == "quit":
        return False

    if command in ("refresh", "replan", "connect_remote"):
        try:
            if state.is_remote_mode:
                assert state.remote_source is not None and state.remote_target is not None
                state.mode = TuiMode.APPLYING
                state.progress_tick = 0
                state.apply_progress = SyncProgress(
                    completed_actions=0,
                    total_actions=1,
                    completed_nodes=0,
                    total_nodes=1,
                    stage=(
                        f"Loading manifest from {state.remote_route_label()} "
                        "(read-only --manifest-only)..."
                    ),
                )
                if on_render is not None:
                    on_render(state)
                new_plan = load_remote_tui_plan(
                    state.paths,
                    state.remote_source,
                    state.remote_target,
                    project_override=state.project_override,
                    include_subagents=state.opt_include_subagents,
                )
                state.apply_progress = None
                state.mode = TuiMode.BROWSE
                projects = discover_projects(state.paths.config_dir)
                state.apply_new_plan(new_plan, projects=projects)
                state.status_banner = (
                    f"Loaded {len(new_plan.actions)} session(s) for {state.remote_route_label()}"
                )
            else:
                projects = (
                    discover_projects(state.paths.config_dir) if command == "refresh" else None
                )
                new_plan = build_sync_plan(
                    state.paths,
                    state.direction,
                    project_override=state.project_override,
                )
                state.apply_new_plan(new_plan, projects=projects)
        except Exception as exc:
            state.apply_progress = None
            state.mode = TuiMode.BROWSE
            state.status_banner = f"Load error: {exc}"
        return True

    if command == "execute_dry_run":
        try:
            if state.is_remote_mode:
                targets = state.target_actions()
                filtered = filter_plan_for_keys(state.plan, {action_key(a) for a in targets})
                state.last_result = SyncResult(plan=filtered, dry_run=True, outcomes=())
            else:
                exec_plan = build_execution_plan(state, force=False)
                state.last_result = execute_sync_plan(exec_plan, dry_run=True)
        except Exception as exc:
            state.status_banner = f"Dry-run error: {exc}"
            state.mode = TuiMode.BROWSE
        return True

    if command == "execute_apply":
        if state.is_remote_mode:
            return _execute_remote_apply(state, on_render=on_render)
        try:
            targets = state.effective_writable_actions()
            total_nodes = sum(len(a.source_tree.all_sessions()) for a in targets)
            state.mode = TuiMode.APPLYING
            state.progress_tick = 0
            state.apply_progress = SyncProgress(
                completed_actions=0,
                total_actions=len(targets),
                completed_nodes=0,
                total_nodes=total_nodes,
                current_action=targets[0] if targets else None,
                stage="Planning selected sessions...",
            )
            if on_render is not None:
                on_render(state)

            exec_plan = build_execution_plan(
                state,
                force=state.opt_force,
                as_new=state.opt_as_new,
            )

            def _on_progress(prog: SyncProgress) -> None:
                state.apply_progress = prog
                state.progress_tick += 1
                if on_render is not None:
                    on_render(state)

            result = execute_sync_plan(
                exec_plan,
                dry_run=False,
                live_rpc=state.opt_live_rpc,
                allow_live=state.opt_allow_live,
                backup=state.opt_backup,
                on_progress=_on_progress,
            )
            state.last_result = result
            if result.succeeded and result.applied_count > 0:
                if state.apply_progress is not None:
                    state.apply_progress = SyncProgress(
                        completed_actions=state.apply_progress.total_actions,
                        total_actions=state.apply_progress.total_actions,
                        completed_nodes=state.apply_progress.total_nodes,
                        total_nodes=state.apply_progress.total_nodes,
                        current_action=None,
                        stage="Refreshing plan...",
                        bytes_written=state.apply_progress.bytes_written,
                        succeeded_count=state.apply_progress.succeeded_count,
                        failed_count=state.apply_progress.failed_count,
                        recent_items=state.apply_progress.recent_items,
                    )
                    state.progress_tick += 1
                    if on_render is not None:
                        on_render(state)
                state.selected_keys.clear()
                refreshed = build_sync_plan(
                    state.paths,
                    state.direction,
                    project_override=state.project_override,
                )
                state.apply_new_plan(refreshed)
            state.apply_progress = None
            state.mode = TuiMode.RESULT_SUMMARY
            state.modal_scroll = 0
        except Exception as exc:
            state.apply_progress = None
            state.status_banner = f"Apply error: {exc}"
            state.mode = TuiMode.BROWSE
        return True

    return True


def _execute_remote_apply(
    state: TuiState,
    *,
    on_render: Callable[[TuiState], None] | None = None,
) -> bool:
    assert state.remote_source is not None and state.remote_target is not None
    targets = state.effective_writable_actions()
    if not targets:
        state.mode = TuiMode.RESULT_SUMMARY
        state.last_result = SyncResult(plan=state.plan, dry_run=False, outcomes=())
        return True

    try:
        state.mode = TuiMode.APPLYING
        state.progress_tick = 0
        total_nodes = sum(
            len(a.source_tree.all_sessions()) if state.opt_include_subagents else 1
            for a in targets
        )
        state.apply_progress = SyncProgress(
            completed_actions=0,
            total_actions=len(targets),
            completed_nodes=0,
            total_nodes=total_nodes,
            current_action=targets[0],
            stage=f"Streaming {len(targets)} session(s): {state.remote_route_label()}...",
        )
        if on_render is not None:
            on_render(state)

        transfer_res = transfer_sessions(
            state.remote_source,
            state.remote_target,
            paths=state.paths,
            session_ids=[a.source_session_id for a in targets],
            project_override=state.project_override,
            as_new=state.opt_as_new,
            force=state.opt_force,
            live_rpc=state.opt_live_rpc,
            allow_live=state.opt_allow_live,
            no_backup=not state.opt_backup,
            dry_run=False,
            as_json=True,
            include_subagents=state.opt_include_subagents,
        )

        if transfer_res.error:
            state.last_result = SyncResult(
                plan=state.plan,
                dry_run=False,
                blocked_reason=transfer_res.error,
            )
        elif transfer_res.import_result is not None:
            imp = transfer_res.import_result
            sync_plan = _import_plan_to_sync_plan(imp.plan, state.paths, state.direction)
            outcomes = tuple(
                ActionOutcome(
                    action=sync_plan.actions[i] if i < len(sync_plan.actions) else targets[0],
                    applied=o.applied,
                    success=o.success,
                    error=o.error,
                    bytes_written=o.bytes_written,
                )
                for i, o in enumerate(imp.outcomes)
            )
            state.last_result = SyncResult(
                plan=sync_plan,
                dry_run=False,
                outcomes=outcomes,
                blocked_reason=imp.blocked_reason,
            )
        else:
            payload = json.loads(transfer_res.stdout) if transfer_res.stdout.strip() else {}
            sync_plan = _json_plan_to_sync_plan(
                payload,
                paths=state.paths,
                source=state.remote_source,
                target=state.remote_target,
                direction=state.direction,
            )
            action_by_src = {a.source_session_id: a for a in sync_plan.actions}
            outcomes = tuple(
                ActionOutcome(
                    action=action_by_src.get(str(o.get("source_session_id") or ""), targets[0]),
                    applied=bool(o.get("applied", False)),
                    success=bool(o.get("success", False)),
                    error=str(o["error"]) if o.get("error") else None,
                    bytes_written=int(o.get("bytes_written") or 0),
                )
                for o in (payload.get("outcomes") or ())
                if isinstance(o, dict)
            )
            state.last_result = SyncResult(
                plan=sync_plan,
                dry_run=False,
                outcomes=outcomes,
                blocked_reason=(
                    str(payload["blocked_reason"]) if payload.get("blocked_reason") else None
                ),
            )

        if on_render is not None and state.apply_progress is not None:
            state.apply_progress = SyncProgress(
                completed_actions=len(targets),
                total_actions=len(targets),
                completed_nodes=total_nodes,
                total_nodes=total_nodes,
                current_action=None,
                stage="Transfer complete — refreshing...",
                bytes_written=sum(o.bytes_written for o in state.last_result.outcomes),
                succeeded_count=state.last_result.applied_count,
                failed_count=state.last_result.failed_count,
            )
            state.progress_tick += 1
            on_render(state)

        state.apply_progress = None
        state.mode = TuiMode.RESULT_SUMMARY
        state.modal_scroll = 0
        if state.last_result.succeeded and state.last_result.applied_count > 0:
            state.selected_keys.clear()
    except Exception as exc:
        state.apply_progress = None
        state.status_banner = f"Remote transfer error: {exc}"
        state.mode = TuiMode.BROWSE
    return True


def _get_terminal_size() -> tuple[int, int]:
    size = shutil.get_terminal_size(fallback=(100, 30))
    return max(20, size.columns), max(10, size.lines)


def _utf8_expected_length(first_byte: int) -> int:
    if first_byte < 0x80:
        return 1
    if 0xC2 <= first_byte <= 0xDF:
        return 2
    if 0xE0 <= first_byte <= 0xEF:
        return 3
    if 0xF0 <= first_byte <= 0xF4:
        return 4
    return 1


def _read_key_posix(fd: int, timeout: float = 0.05) -> str | None:
    import select

    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except (InterruptedError, OSError):
        return None
    if not ready:
        return None

    try:
        first = os.read(fd, 1)
    except (InterruptedError, OSError):
        return None
    if not first:
        return None

    if first == b"\x1b":
        buf = bytearray(first)
        while len(buf) < 8:
            try:
                more, _, _ = select.select([fd], [], [], 0.03)
            except (InterruptedError, OSError):
                break
            if not more:
                break
            try:
                nxt = os.read(fd, 1)
            except (InterruptedError, OSError):
                break
            if not nxt:
                break
            buf.extend(nxt)
            if bytes(buf) in _ESCAPE_MAP:
                break
            last = nxt[0]
            if len(buf) >= 3 and (0x40 <= last <= 0x7E):
                break
        return decode_escape_sequence(bytes(buf))

    expected = _utf8_expected_length(first[0])
    if expected > 1:
        buf = bytearray(first)
        while len(buf) < expected:
            try:
                more, _, _ = select.select([fd], [], [], 0.03)
            except (InterruptedError, OSError):
                break
            if not more:
                break
            try:
                nxt = os.read(fd, 1)
            except (InterruptedError, OSError):
                break
            if not nxt:
                break
            buf.extend(nxt)
        return decode_escape_sequence(bytes(buf))

    return decode_escape_sequence(first)


def _enable_windows_ansi() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _read_key_windows(timeout: float = 0.05) -> str | None:
    import msvcrt  # type: ignore[import-not-found]

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if msvcrt.kbhit():  # type: ignore[attr-defined]
            ch: str = msvcrt.getwch()  # type: ignore[attr-defined]
            if ch in ("\x00", "\xe0"):
                ext: str = msvcrt.getwch()  # type: ignore[attr-defined]
                win_map = {
                    "H": "UP",
                    "P": "DOWN",
                    "K": "LEFT",
                    "M": "RIGHT",
                    "G": "HOME",
                    "O": "END",
                    "I": "PAGE_UP",
                    "Q": "PAGE_DOWN",
                    "S": "DELETE",
                }
                return win_map.get(ext, "")
            if ch in ("\r", "\n"):
                return "ENTER"
            if ch == "\x1b":
                return "ESC"
            if ch in ("\x08", "\x7f"):
                return "BACKSPACE"
            if ch == "\t":
                return "TAB"
            if ch == "\x03":
                return "CTRL_C"
            if ch == "\x0c":
                return "CTRL_L"
            if ch == "\x15":
                return "CTRL_U"
            if ch == " ":
                return "SPACE"
            return ch if ch.isprintable() else ""
        time.sleep(0.01)
    return None


def _write_frame(frame: str, *, clear: bool = False) -> None:
    prefix = "\033[2J\033[H" if clear else "\033[H"
    payload = prefix + frame.replace("\n", "\r\n")
    sys.stdout.write(payload)
    sys.stdout.flush()


def run_tui(
    paths: StorePaths,
    *,
    direction: Direction = Direction.BIDIRECTIONAL,
    project_override: str | None = None,
    remote_source: TransferEndpoint | None = None,
    remote_target: TransferEndpoint | None = None,
) -> int:
    """Launch the interactive full-screen TUI. Returns 2 if stdin/stdout is not a TTY."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "agy-sync TUI requires an interactive terminal (TTY).\n"
            "Use `agy-sync plan` or `agy-sync sync` for non-interactive output.",
            file=sys.stderr,
        )
        return 2

    state = load_tui_state(
        paths,
        direction=direction,
        project_override=project_override,
        remote_source=remote_source,
        remote_target=remote_target,
    )

    if sys.platform == "win32":
        return _run_loop_windows(state)
    return _run_loop_posix(state)


def _run_loop_posix(state: TuiState) -> int:
    import termios
    import tty

    fd = sys.stdin.fileno()
    orig_attrs = termios.tcgetattr(fd)
    resized = False
    prev_winch: Any = None
    has_winch = hasattr(signal, "SIGWINCH")

    def _on_winch(_signum: int, _frame: Any) -> None:
        nonlocal resized
        resized = True

    try:
        if has_winch:
            try:
                prev_winch = signal.getsignal(signal.SIGWINCH)
                signal.signal(signal.SIGWINCH, _on_winch)
            except (ValueError, OSError):
                has_winch = False

        tty.setraw(fd)
        sys.stdout.write(_ALT_SCREEN_ENTER)
        sys.stdout.flush()

        last_size = _get_terminal_size()
        needs_redraw = True
        needs_clear = True

        while True:
            cur_size = _get_terminal_size()
            if resized or cur_size != last_size:
                resized = False
                last_size = cur_size
                needs_redraw = True
                needs_clear = True

            if needs_redraw:
                frame = render_screen(state, last_size[0], last_size[1])
                _write_frame(frame, clear=needs_clear)
                needs_redraw = False
                needs_clear = False

            key = _read_key_posix(fd, timeout=0.05)
            if key is None or not key:
                continue

            cmd = handle_key(state, key)
            if cmd is not None:

                def _render_live(st: TuiState) -> None:
                    cur = _get_terminal_size()
                    _write_frame(render_screen(st, cur[0], cur[1]), clear=False)

                keep_running = perform_tui_command(state, cmd, on_render=_render_live)
                if not keep_running:
                    break
            needs_redraw = True
    except KeyboardInterrupt:
        return 0
    finally:
        with suppress(OSError):
            sys.stdout.write(_ALT_SCREEN_EXIT)
            sys.stdout.flush()
        with suppress(Exception):
            termios.tcsetattr(fd, termios.TCSADRAIN, orig_attrs)
        if has_winch and prev_winch is not None:
            with suppress(ValueError, OSError):
                signal.signal(signal.SIGWINCH, prev_winch)
    return 0


def _run_loop_windows(state: TuiState) -> int:
    _enable_windows_ansi()
    try:
        sys.stdout.write(_ALT_SCREEN_ENTER)
        sys.stdout.flush()

        last_size = _get_terminal_size()
        needs_redraw = True
        needs_clear = True

        while True:
            cur_size = _get_terminal_size()
            if cur_size != last_size:
                last_size = cur_size
                needs_redraw = True
                needs_clear = True

            if needs_redraw:
                frame = render_screen(state, last_size[0], last_size[1])
                _write_frame(frame, clear=needs_clear)
                needs_redraw = False
                needs_clear = False

            key = _read_key_windows(timeout=0.05)
            if key is None or not key:
                continue

            cmd = handle_key(state, key)
            if cmd is not None:

                def _render_live(st: TuiState) -> None:
                    cur = _get_terminal_size()
                    _write_frame(render_screen(st, cur[0], cur[1]), clear=False)

                keep_running = perform_tui_command(state, cmd, on_render=_render_live)
                if not keep_running:
                    break
            needs_redraw = True
    except KeyboardInterrupt:
        return 0
    finally:
        with suppress(OSError):
            sys.stdout.write(_ALT_SCREEN_EXIT)
            sys.stdout.flush()
    return 0
