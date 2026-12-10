"""Comprehensive isolated tests for the interactive agy-sync TUI."""

from __future__ import annotations

import io
import signal
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from agy_sync.cli import main
from agy_sync.mapper import map_cid
from agy_sync.models import (
    ActionKind,
    ActionOutcome,
    DaemonInfo,
    DaemonStatus,
    Direction,
    ProjectInfo,
    SessionSummary,
    SessionTree,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncResult,
)
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
from agy_sync.transfer import TransferEndpoint, discover_ssh_hosts
from agy_sync.tui import (
    _ALT_SCREEN_ENTER,
    _ALT_SCREEN_EXIT,
    _run_loop_posix,
    build_execution_plan,
    decode_escape_sequence,
    load_tui_state,
    perform_tui_command,
    run_tui,
)
from agy_sync.tui_render import (
    _render_session_list,
    _Style,
    ansi_pad,
    ansi_truncate,
    render_screen,
    should_use_color,
)
from agy_sync.tui_state import (
    FilterKind,
    TuiMode,
    TuiState,
    action_key,
    build_project_choices,
    char_width,
    display_width,
    filter_plan_for_keys,
    handle_key,
    pad_display,
    sanitize_single_line,
    strip_ansi,
    truncate_display,
    visible_width,
    wrap_display,
)
from tests.conftest import (
    create_conv_db,
    insert_summary_row,
    make_raw_summary_blob,
    make_trajectory_metadata_blob,
    snapshot_tree,
    write_project_json,
)


def _seed_session(
    paths: StorePaths,
    *,
    store: StoreKind,
    cid: str,
    title: str,
    step_count: int = 2,
    workspace_uri: str = "file:///demo/alpha",
    project_id: str = "default-cli-project",
    last_modified_time: str = "2026-12-03 17:00:00.000000+00:00",
    parent_cid: str = "",
) -> None:
    store_dir = paths.dir_for(store)
    depth = 1 if parent_cid else 0
    meta = make_trajectory_metadata_blob(
        root_cid=parent_cid or cid,
        project_id=project_id,
        parent_cid=parent_cid,
        workspace_uris=(workspace_uri,),
        nesting_depth=depth,
    )
    create_conv_db(
        store_dir,
        cid=cid,
        trajectory_id=f"traj-{cid[:8]}",
        source_int=store.trajectory_source_int,
        meta_blob=meta,
        steps=[(i, 1, 3, None, b"", 0) for i in range(step_count)],
    )
    insert_summary_row(
        store_dir,
        cid=cid,
        title=title,
        store=store,
        project_id=project_id,
        workspace_uris=[workspace_uri],
        step_count=step_count,
        last_modified_time=last_modified_time,
        parent_conversation_id=parent_cid,
        nesting_depth=depth,
        raw_summary=make_raw_summary_blob(
            title=title,
            step_count=step_count,
            trajectory_id=f"traj-{cid[:8]}",
            meta_blob=meta,
        ),
    )


def _make_synthetic_action(
    *,
    sid: str,
    tid: str,
    title: str,
    kind: ActionKind = ActionKind.CREATE,
    direction: Direction = Direction.CLI_TO_DESKTOP,
    is_back_sync: bool = False,
    step_count: int = 5,
    descendant_count: int = 0,
    project_id: str = "p1",
    project_name: str = "Dự án Tiếng Việt",
    workspace_uris: tuple[str, ...] = ("file:///demo/viet",),
    reason: str = "new session",
    warnings: tuple[str, ...] = (),
) -> SyncAction:
    src_store = direction.source_store
    dst_store = direction.target_store
    root = SessionSummary(
        session_id=sid,
        store=src_store,
        title=title,
        project_id=project_id,
        workspace_uris=workspace_uris,
        source=src_store.trajectory_source_int,
        step_count=step_count,
        last_modified_ms=1764781200000,
        created_ms=1764781000000,
        app_data_dir=src_store.app_data_dir,
        last_modified_time="2026-12-03 17:00:00.000000+00:00",
    )
    descendants = tuple(
        SessionSummary(
            session_id=f"{sid[:28]}-{i:07d}",
            store=src_store,
            title=f"Subagent {i}",
            project_id=project_id,
            workspace_uris=workspace_uris,
            source=src_store.trajectory_source_int,
            step_count=2,
            last_modified_ms=1764781200000,
            created_ms=1764781000000,
            app_data_dir=src_store.app_data_dir,
            parent_conversation_id=sid,
            is_subagent=True,
        )
        for i in range(descendant_count)
    )
    return SyncAction(
        kind=kind,
        direction=direction,
        source_store=src_store,
        target_store=dst_store,
        source_session_id=sid,
        target_session_id=tid,
        title=title,
        reason=reason,
        source_tree=SessionTree(root=root, descendants=descendants),
        id_map={sid: tid},
        target_project_id=project_id,
        target_project_name=project_name,
        warnings=warnings,
        is_back_sync=is_back_sync,
    )


def _make_rich_state(
    tmp_path: Path,
    *,
    desktop_running: bool = False,
    cli_running: bool = False,
) -> TuiState:
    paths = StorePaths(
        cli_dir=tmp_path / "cli",
        app_dir=tmp_path / "app",
        config_dir=tmp_path / "cfg",
        state_file=tmp_path / "state.json",
        backup_dir=tmp_path / "backups",
    )
    projects = (
        ProjectInfo(
            project_id="p1",
            name="Dự án Tiếng Việt",
            folder_uri="file:///demo/viet",
            workspace_path=Path("/demo/viet"),
        ),
        ProjectInfo(
            project_id="p2",
            name="日本語プロジェクト",
            folder_uri="file:///demo/jp",
            workspace_path=Path("/demo/jp"),
        ),
        ProjectInfo(
            project_id="p3",
            name="AlphaRepo",
            folder_uri="file:///demo/alpha",
            workspace_path=Path("/demo/alpha"),
        ),
        ProjectInfo(
            project_id="outside-of-project",
            name="Outside of Project",
            folder_uri="",
            workspace_path=None,
            is_sentinel=True,
        ),
    )
    nfc_title = "Tiếng Việt NFC: Đồng bộ hội thoại tự động với nhiều dấu rất dài"
    nfd_title = unicodedata.normalize(
        "NFD", "Tiếng Việt NFD: Đồng bộ hội thoại tự động với nhiều dấu rất dài"
    )
    cjk_title = "日本語と中文の混在タイトル：テスト会話データ同期処理の確認"
    actions = (
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000001",
            tid="20000000-0000-4000-8000-000000000001",
            title=nfc_title,
            kind=ActionKind.CREATE,
            direction=Direction.CLI_TO_DESKTOP,
            descendant_count=3,
        ),
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000002",
            tid="20000000-0000-4000-8000-000000000002",
            title=nfd_title,
            kind=ActionKind.UPDATE,
            direction=Direction.CLI_TO_DESKTOP,
            reason="source has newer steps",
        ),
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000003",
            tid="20000000-0000-4000-8000-000000000003",
            title=cjk_title,
            kind=ActionKind.UPDATE,
            direction=Direction.DESKTOP_TO_CLI,
            is_back_sync=True,
            project_id="default-cli-project",
            project_name="CLI Project",
            reason="back-sync fast-forward",
        ),
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000004",
            tid="20000000-0000-4000-8000-000000000004",
            title="Diverged\nConflict\tTitle\x00Check",
            kind=ActionKind.CONFLICT,
            direction=Direction.CLI_TO_DESKTOP,
            reason="diverged: both origin and target mirror modified since last sync",
            warnings=("re-run with --force to overwrite target mirror",),
        ),
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000005",
            tid="20000000-0000-4000-8000-000000000005",
            title="Already Synced Conversation",
            kind=ActionKind.UP_TO_DATE,
            direction=Direction.CLI_TO_DESKTOP,
            reason="target mirror is up to date",
        ),
        _make_synthetic_action(
            sid="10000000-0000-4000-8000-000000000006",
            tid="20000000-0000-4000-8000-000000000006",
            title="Legacy Skipped Item",
            kind=ActionKind.SKIP,
            direction=Direction.DESKTOP_TO_CLI,
            project_id="default-cli-project",
            project_name="CLI Project",
            reason="already planned in cli-to-desktop in this run",
        ),
    )
    daemons = DaemonStatus(
        cli_daemons=(
            (DaemonInfo(StoreKind.CLI, tmp_path / "cli.lock", 1111, True),) if cli_running else ()
        ),
        desktop_daemons=(
            (DaemonInfo(StoreKind.DESKTOP, tmp_path / "desk.lock", 2222, True),)
            if desktop_running
            else ()
        ),
    )
    plan_warnings: list[str] = []
    if desktop_running:
        plan_warnings.append(
            "Desktop daemon is running; direct writes will be blocked unless --live-rpc is used"
        )
    if cli_running:
        plan_warnings.append(
            "CLI daemon is running; direct writes will be blocked unless --allow-live is used"
        )
    plan = SyncPlan(
        direction=Direction.BIDIRECTIONAL,
        paths=paths,
        daemon_status=daemons,
        actions=actions,
        warnings=tuple(plan_warnings),
    )
    return TuiState(paths=paths, projects=projects, plan=plan)


def test_unicode_display_width_truncate_pad_wrap_and_ansi() -> None:
    nfc = "Tiếng Việt"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    assert display_width(nfc) == display_width(nfd) == 10
    assert char_width("\u0301") == 0
    assert char_width("\x00") == 0
    assert char_width("中") == 2
    assert char_width("A") == 1

    cjk = "日本語テスト"
    assert display_width(cjk) == 12

    colored = f"\033[1;36m{nfc}\033[0m"
    assert strip_ansi(colored) == nfc
    assert visible_width(colored) == 10

    assert sanitize_single_line("Hello\n\tWorld\x00!\r\n  Next") == "Hello World! Next"

    trunc_nfc = truncate_display("Tiếng Việt rất dài", 12)
    trunc_nfd = truncate_display(unicodedata.normalize("NFD", "Tiếng Việt rất dài"), 12)
    assert display_width(trunc_nfc) <= 12
    assert display_width(trunc_nfd) <= 12
    assert trunc_nfc.endswith("...")
    assert trunc_nfd.endswith("...")

    nfd_edge = unicodedata.normalize("NFD", "ếabcd")
    trunc_edge = truncate_display(nfd_edge, 4)
    assert display_width(trunc_edge) == 4
    assert trunc_edge == unicodedata.normalize("NFD", "ế") + "..."

    trunc_cjk = truncate_display(cjk, 7)
    assert display_width(trunc_cjk) <= 7
    assert trunc_cjk == "日本..."

    assert truncate_display("abcdef", 2) == ".."
    assert truncate_display("abcdef", 0) == ""

    assert display_width(pad_display(nfd, 14, align="left")) == 14
    assert display_width(pad_display(nfd, 14, align="right")) == 14
    assert display_width(pad_display(cjk, 16, align="center")) == 16
    assert pad_display("hi", 6, align="right") == "    hi"
    assert pad_display("hi", 6, align="center") == "  hi  "

    wrapped_vn = wrap_display(unicodedata.normalize("NFD", "Đồng bộ hội thoại tự động"), 10)
    assert all(display_width(line) <= 10 for line in wrapped_vn)
    wrapped_cjk = wrap_display("日本語と中文の連続トークン", 7)
    assert len(wrapped_cjk) >= 4
    assert all(display_width(line) <= 7 for line in wrapped_cjk)

    ansi_trunc = ansi_truncate("\033[1m日本語テスト\033[0m", 5)
    assert visible_width(ansi_trunc) <= 5
    assert ansi_trunc.endswith("\033[0m")
    ansi_padded = ansi_pad("\033[32mTiếng Việt\033[0m", 15)
    assert visible_width(ansi_padded) == 15


def test_decode_escape_sequence_posix_and_utf8() -> None:
    expected: dict[bytes, str] = {
        b"\x1b[A": "UP",
        b"\x1bOA": "UP",
        b"\x1b[1;5A": "UP",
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
        b"\x1b": "ESC",
        b"\r": "ENTER",
        b"\n": "ENTER",
        b"\x7f": "BACKSPACE",
        b"\x08": "BACKSPACE",
        b"\t": "TAB",
        b"\x03": "CTRL_C",
        b"\x0c": "CTRL_L",
        b"\x15": "CTRL_U",
        b" ": "SPACE",
        b"x": "x",
        "ế".encode(): "ế",
        "中".encode(): "中",
        b"": "",
        b"\xff\xfe": "",
        b"\x1b[999~": "",
    }
    for raw, canonical in expected.items():
        assert decode_escape_sequence(raw) == canonical


def test_handle_key_all_seven_modes_and_toggles(tmp_path: Path) -> None:
    state = _make_rich_state(tmp_path, desktop_running=True, cli_running=False)
    assert state.mode is TuiMode.BROWSE
    assert state.opt_live_rpc is True
    assert state.opt_backup is True

    assert handle_key(state, "j") is None
    assert state.cursor == 1
    assert handle_key(state, "k") is None
    assert state.cursor == 0
    assert handle_key(state, "G") is None
    assert state.cursor == len(state.plan.actions) - 1
    assert handle_key(state, "g") is None
    assert state.cursor == 0
    assert handle_key(state, "PAGE_DOWN") is None
    assert state.cursor == len(state.plan.actions) - 1
    assert handle_key(state, "PAGE_UP") is None
    assert state.cursor == 0

    assert handle_key(state, "SPACE") is None
    assert action_key(state.plan.actions[0]) in state.selected_keys
    assert handle_key(state, "SPACE") is None
    assert not state.selected_keys

    assert handle_key(state, "a") is None
    assert len(state.selected_keys) == 4
    assert handle_key(state, "a") is None
    assert not state.selected_keys

    handle_key(state, "SPACE")
    assert handle_key(state, "c") is None
    assert not state.selected_keys

    assert handle_key(state, "2") == "replan"
    assert state.direction is Direction.CLI_TO_DESKTOP
    assert handle_key(state, "2") is None
    assert handle_key(state, "3") == "replan"
    assert state.direction is Direction.DESKTOP_TO_CLI
    assert handle_key(state, "1") == "replan"
    assert state.direction is Direction.BIDIRECTIONAL

    assert state.filter_kind is FilterKind.ALL
    handle_key(state, "f")
    assert state.filter_kind is FilterKind.ACTIONABLE
    assert len(state.visible_actions()) == 4
    handle_key(state, "TAB")
    assert state.filter_kind is FilterKind.BACK_SYNC
    assert len(state.visible_actions()) == 1
    handle_key(state, "f")
    assert state.filter_kind is FilterKind.UP_TO_DATE
    assert len(state.visible_actions()) == 1
    handle_key(state, "f")
    assert state.filter_kind is FilterKind.ALL

    handle_key(state, "/")
    assert state.mode is TuiMode.SEARCH
    for ch in "synced":
        handle_key(state, ch)
    assert state.search_query == "synced"
    assert len(state.visible_actions()) == 1
    handle_key(state, "BACKSPACE")
    assert state.search_query == "synce"
    handle_key(state, "SPACE")
    assert state.search_query == "synce "
    handle_key(state, "CTRL_U")
    assert state.search_query == ""
    for ch in "日本語":
        handle_key(state, ch)
    handle_key(state, "ENTER")
    assert state.mode is TuiMode.BROWSE
    assert state.search_query == "日本語"
    assert len(state.visible_actions()) == 1
    handle_key(state, "ESC")
    assert state.search_query == ""
    assert len(state.visible_actions()) == 6

    handle_key(state, "/")
    handle_key(state, "a")
    handle_key(state, "ESC")
    assert state.mode is TuiMode.BROWSE
    assert state.search_query == ""

    state.project_override = "alpharepo"
    handle_key(state, "p")
    assert state.mode is TuiMode.PROJECT_PICKER
    choices = build_project_choices(state.projects)
    alpha_idx = next(i for i, c in enumerate(choices) if c.override_value == "p3")
    assert state.modal_cursor == alpha_idx
    handle_key(state, "UP")
    assert state.modal_cursor == alpha_idx - 1
    handle_key(state, "DOWN")
    assert state.modal_cursor == alpha_idx
    assert handle_key(state, "ENTER") == "replan"
    assert state.mode is TuiMode.BROWSE
    assert state.project_override == "p3"

    handle_key(state, "p")
    assert handle_key(state, "ESC") is None
    assert state.mode is TuiMode.BROWSE

    assert handle_key(state, "d") == "execute_dry_run"
    assert state.mode is TuiMode.DRY_RUN_PREVIEW
    handle_key(state, "DOWN")
    assert state.modal_scroll == 1
    handle_key(state, "UP")
    assert state.modal_scroll == 0
    handle_key(state, "x")
    assert state.mode is TuiMode.CONFIRM_APPLY
    assert state.opt_live_rpc is True

    handle_key(state, "l")
    assert state.opt_live_rpc is False
    handle_key(state, "w")
    assert state.opt_allow_live is True
    handle_key(state, "F")
    assert state.opt_force is True
    handle_key(state, "b")
    assert state.opt_backup is False
    assert handle_key(state, "y") == "execute_apply"

    handle_key(state, "ESC")
    assert state.mode is TuiMode.BROWSE

    cli_only_action = state.plan.actions[2]
    state.selected_keys = {action_key(cli_only_action)}
    handle_key(state, "x")
    assert state.mode is TuiMode.CONFIRM_APPLY
    assert state.opt_live_rpc is False
    handle_key(state, "n")
    assert state.mode is TuiMode.BROWSE

    state.mode = TuiMode.RESULT_SUMMARY
    handle_key(state, "DOWN")
    assert state.modal_scroll == 1
    assert handle_key(state, "ENTER") == "refresh"
    assert state.mode is TuiMode.BROWSE

    handle_key(state, "?")
    assert state.mode is TuiMode.HELP
    handle_key(state, "j")
    assert state.modal_scroll == 1
    handle_key(state, "ESC")
    assert state.mode is TuiMode.BROWSE

    assert handle_key(state, "r") == "refresh"
    assert handle_key(state, "CTRL_L") == "refresh"
    assert handle_key(state, "q") == "quit"
    assert handle_key(state, "CTRL_C") == "quit"


@pytest.mark.parametrize(
    ("width", "height"),
    [(60, 18), (80, 24), (105, 30), (106, 30), (140, 40)],
)
@pytest.mark.parametrize("color", [True, False])
def test_render_screen_all_modes_exact_dimensions(
    tmp_path: Path,
    width: int,
    height: int,
    color: bool,
) -> None:
    state = _make_rich_state(tmp_path, desktop_running=True, cli_running=True)
    state.project_override = "p1"
    state.selected_keys = {
        action_key(state.plan.actions[0]),
        action_key(state.plan.actions[2]),
        action_key(state.plan.actions[3]),
    }
    state.last_result = SyncResult(
        plan=state.plan,
        dry_run=False,
        outcomes=(
            ActionOutcome(
                action=state.plan.actions[0],
                applied=True,
                success=True,
                bytes_written=2048,
            ),
            ActionOutcome(
                action=state.plan.actions[3],
                applied=False,
                success=False,
                error="RPC failed: connection refused",
            ),
        ),
    )

    for mode in TuiMode:
        state.mode = mode
        if mode is TuiMode.SEARCH:
            state.search_query = "Tiếng Việt"
        else:
            state.search_query = ""
        frame = render_screen(state, width, height, color=color)
        lines = frame.split("\n")
        assert len(lines) == height, (
            f"{mode} {width}x{height} color={color}: got {len(lines)} lines"
        )
        for idx, line in enumerate(lines):
            assert visible_width(line) == width, (
                f"{mode} {width}x{height} color={color} row {idx}: width={visible_width(line)}"
            )
            if not color:
                assert "\x1b" not in line


def test_render_layout_breakpoints_small_height_and_no_color(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_rich_state(tmp_path)

    narrow_lines = render_screen(state, 105, 30, color=False).split("\n")
    wide_lines = render_screen(state, 106, 30, color=False).split("\n")
    assert "Sessions (" in narrow_lines[2] and "Inspector" not in narrow_lines[2]
    assert "Sessions (" in wide_lines[2] and "Inspector" in wide_lines[2]

    list_h3 = _render_session_list(state, 80, 3, _Style(False))
    assert len(list_h3) == 3
    frame_h7 = render_screen(state, 80, 7, color=False).split("\n")
    assert len(frame_h7) == 7
    assert "Quit" in frame_h7[-1]

    state.project_override = "alpharepo"
    state.mode = TuiMode.PROJECT_PICKER
    picker_frame = render_screen(state, 90, 24, color=False)
    assert "(●) AlphaRepo" in picker_frame

    state.mode = TuiMode.RESULT_SUMMARY
    state.last_result = SyncResult(
        plan=state.plan,
        dry_run=False,
        blocked_reason="Desktop daemon is running; close Desktop or pass --live-rpc",
    )
    blocked_frame = render_screen(state, 60, 18, color=False)
    assert "Sync Blocked" in blocked_frame
    assert len(blocked_frame.split("\n")) == 18

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert should_use_color() is True
    assert should_use_color(False) is False

    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_color() is False
    assert "\x1b" not in render_screen(state, 80, 24)

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "dumb")
    assert should_use_color() is False
    assert "\x1b" not in render_screen(state, 80, 24)


def test_e2e_partial_selection_in_bidirectional_mode(isolated_paths: StorePaths) -> None:
    write_project_json(
        isolated_paths.config_dir,
        "alpha.json",
        {
            "id": "proj-alpha",
            "name": "Alpha",
            "projectResources": {"resources": [{"folderUri": "file:///demo/alpha"}]},
        },
    )
    c1 = "51000000-0000-4000-8000-000000000001"
    c2 = "51000000-0000-4000-8000-000000000002"
    d1 = "52000000-0000-4000-8000-000000000001"
    d2 = "52000000-0000-4000-8000-000000000002"
    _seed_session(isolated_paths, store=StoreKind.CLI, cid=c1, title="CLI One")
    _seed_session(isolated_paths, store=StoreKind.CLI, cid=c2, title="CLI Two")
    _seed_session(
        isolated_paths, store=StoreKind.DESKTOP, cid=d1, title="Desk One", project_id="proj-alpha"
    )
    _seed_session(
        isolated_paths, store=StoreKind.DESKTOP, cid=d2, title="Desk Two", project_id="proj-alpha"
    )

    state = load_tui_state(isolated_paths, direction=Direction.BIDIRECTIONAL)
    assert len(state.plan.actions) == 4

    state.selected_keys = {(Direction.CLI_TO_DESKTOP.value, c1)}
    exec_single = build_execution_plan(state, force=False)
    assert [(a.direction, a.source_session_id) for a in exec_single.actions] == [
        (Direction.CLI_TO_DESKTOP, c1)
    ]
    res_single = execute_sync_plan(exec_single, dry_run=False)
    assert res_single.succeeded and res_single.applied_count == 1
    assert (
        isolated_paths.app_dir / "conversations" / f"{map_cid(c1, Direction.CLI_TO_DESKTOP)}.db"
    ).is_file()
    assert not (
        isolated_paths.app_dir / "conversations" / f"{map_cid(c2, Direction.CLI_TO_DESKTOP)}.db"
    ).exists()
    assert not (
        isolated_paths.cli_dir / "conversations" / f"{map_cid(d1, Direction.DESKTOP_TO_CLI)}.db"
    ).exists()

    state = load_tui_state(isolated_paths, direction=Direction.BIDIRECTIONAL)
    state.selected_keys = {
        (Direction.CLI_TO_DESKTOP.value, c2),
        (Direction.DESKTOP_TO_CLI.value, d1),
    }
    exec_pair = build_execution_plan(state, force=False)
    assert {(a.direction, a.source_session_id) for a in exec_pair.actions} == {
        (Direction.CLI_TO_DESKTOP, c2),
        (Direction.DESKTOP_TO_CLI, d1),
    }
    res_pair = execute_sync_plan(exec_pair, dry_run=False)
    assert res_pair.succeeded and res_pair.applied_count == 2
    assert (
        isolated_paths.app_dir / "conversations" / f"{map_cid(c2, Direction.CLI_TO_DESKTOP)}.db"
    ).is_file()
    assert (
        isolated_paths.cli_dir / "conversations" / f"{map_cid(d1, Direction.DESKTOP_TO_CLI)}.db"
    ).is_file()
    assert not (
        isolated_paths.cli_dir / "conversations" / f"{map_cid(d2, Direction.DESKTOP_TO_CLI)}.db"
    ).exists()


def test_e2e_force_toggle_on_conflict_and_up_to_date_and_skip_safety(
    isolated_paths: StorePaths,
) -> None:
    write_project_json(
        isolated_paths.config_dir,
        "alpha.json",
        {
            "id": "proj-alpha",
            "name": "Alpha",
            "projectResources": {"resources": [{"folderUri": "file:///demo/alpha"}]},
        },
    )
    cid = "53000000-0000-4000-8000-000000000001"
    _seed_session(isolated_paths, store=StoreKind.CLI, cid=cid, title="Sync Me", step_count=2)
    mirror_cid = map_cid(cid, Direction.CLI_TO_DESKTOP)

    init_res = execute_sync_plan(
        build_sync_plan(isolated_paths, Direction.CLI_TO_DESKTOP), dry_run=False
    )
    assert init_res.succeeded and init_res.applied_count == 1

    state_synced = load_tui_state(isolated_paths, direction=Direction.CLI_TO_DESKTOP)
    assert state_synced.plan.actions[0].kind is ActionKind.UP_TO_DATE
    state_synced.selected_keys = {(Direction.CLI_TO_DESKTOP.value, cid)}
    handle_key(state_synced, "x")
    assert len(state_synced.effective_writable_actions()) == 0
    handle_key(state_synced, "F")
    assert len(state_synced.effective_writable_actions()) == 1
    assert handle_key(state_synced, "y") == "execute_apply"
    perform_tui_command(state_synced, "execute_apply")
    assert state_synced.mode is TuiMode.RESULT_SUMMARY
    assert state_synced.last_result is not None
    assert state_synced.last_result.succeeded is True
    assert state_synced.last_result.applied_count == 1

    with sqlite3.connect(str(isolated_paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 6, title = 'CLI Newer', "
            "last_modified_time = '2026-12-04 10:00:00.000000+00:00' WHERE conversation_id = ?",
            (cid,),
        )
        conn.commit()

    state_skip = load_tui_state(isolated_paths, direction=Direction.BIDIRECTIONAL)
    skip_action = next(a for a in state_skip.plan.actions if a.kind is ActionKind.SKIP)
    assert skip_action.direction is Direction.DESKTOP_TO_CLI
    cli_before_skip = snapshot_tree(isolated_paths.cli_dir)
    state_skip.selected_keys = {action_key(skip_action)}
    handle_key(state_skip, "x")
    handle_key(state_skip, "F")
    assert state_skip.effective_writable_actions() == []
    exec_skip = build_execution_plan(state_skip, force=state_skip.opt_force)
    assert all(not a.needs_write for a in exec_skip.actions)
    perform_tui_command(state_skip, "execute_apply")
    assert state_skip.last_result is not None
    assert state_skip.last_result.applied_count == 0
    assert snapshot_tree(isolated_paths.cli_dir) == cli_before_skip

    with sqlite3.connect(str(isolated_paths.app_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 5, title = 'Desk Diverged', "
            "last_modified_time = '2026-12-04 11:00:00.000000+00:00' WHERE conversation_id = ?",
            (mirror_cid,),
        )
        conn.commit()

    state_conflict = load_tui_state(isolated_paths, direction=Direction.BIDIRECTIONAL)
    conflict_action = next(a for a in state_conflict.plan.actions if a.kind is ActionKind.CONFLICT)
    assert conflict_action.source_session_id == cid
    state_conflict.selected_keys = {action_key(conflict_action)}

    exec_no_force = build_execution_plan(state_conflict, force=False)
    assert exec_no_force.actions[0].kind is ActionKind.CONFLICT
    assert not exec_no_force.actions[0].needs_write

    handle_key(state_conflict, "x")
    handle_key(state_conflict, "F")
    assert handle_key(state_conflict, "y") == "execute_apply"
    perform_tui_command(state_conflict, "execute_apply")
    assert state_conflict.mode is TuiMode.RESULT_SUMMARY
    assert state_conflict.last_result is not None
    assert state_conflict.last_result.succeeded is True
    assert state_conflict.last_result.applied_count == 1
    assert any(a.kind is ActionKind.UP_TO_DATE for a in state_conflict.plan.actions)

    with sqlite3.connect(str(isolated_paths.app_dir / "conversation_summaries.db")) as conn:
        row = conn.execute(
            "SELECT title, step_count FROM conversation_summaries WHERE conversation_id = ?",
            (mirror_cid,),
        ).fetchone()
    assert row == ("CLI Newer", 6)


def test_e2e_project_picker_override_and_zero_write_dry_run(isolated_paths: StorePaths) -> None:
    write_project_json(
        isolated_paths.config_dir,
        "alpha.json",
        {
            "id": "proj-alpha",
            "name": "Alpha",
            "projectResources": {"resources": [{"folderUri": "file:///demo/alpha"}]},
        },
    )
    write_project_json(
        isolated_paths.config_dir,
        "beta.json",
        {
            "id": "proj-beta",
            "name": "Beta",
            "projectResources": {"resources": [{"folderUri": "file:///demo/beta"}]},
        },
    )
    cid = "54000000-0000-4000-8000-000000000001"
    _seed_session(
        isolated_paths,
        store=StoreKind.CLI,
        cid=cid,
        title="Pick Target Project",
        workspace_uri="file:///demo/alpha",
    )

    state = load_tui_state(isolated_paths, direction=Direction.CLI_TO_DESKTOP)
    assert state.plan.actions[0].target_project_id == "proj-alpha"

    cli_snap = snapshot_tree(isolated_paths.cli_dir)
    app_snap = snapshot_tree(isolated_paths.app_dir)
    assert handle_key(state, "d") == "execute_dry_run"
    perform_tui_command(state, "execute_dry_run")
    assert state.mode is TuiMode.DRY_RUN_PREVIEW
    assert state.last_result is not None
    assert state.last_result.dry_run is True
    assert snapshot_tree(isolated_paths.cli_dir) == cli_snap
    assert snapshot_tree(isolated_paths.app_dir) == app_snap
    assert not isolated_paths.resolved_state_file().exists()
    handle_key(state, "ESC")

    handle_key(state, "p")
    choices = build_project_choices(state.projects)
    beta_idx = next(i for i, c in enumerate(choices) if c.override_value == "proj-beta")
    state.modal_cursor = beta_idx
    assert handle_key(state, "ENTER") == "replan"
    perform_tui_command(state, "replan")
    assert state.project_override == "proj-beta"
    assert state.plan.actions[0].target_project_id == "proj-beta"

    handle_key(state, "x")
    assert handle_key(state, "y") == "execute_apply"
    perform_tui_command(state, "execute_apply")
    assert state.last_result is not None and state.last_result.applied_count == 1

    mirror_cid = map_cid(cid, Direction.CLI_TO_DESKTOP)
    with sqlite3.connect(str(isolated_paths.app_dir / "conversation_summaries.db")) as conn:
        row = conn.execute(
            "SELECT project_id FROM conversation_summaries WHERE conversation_id = ?",
            (mirror_cid,),
        ).fetchone()
    assert row == ("proj-beta",)


def test_filter_plan_for_keys_preserves_relevant_daemon_warnings(tmp_path: Path) -> None:
    state = _make_rich_state(tmp_path, desktop_running=True, cli_running=True)
    desk_only_key = action_key(state.plan.actions[0])
    filtered = filter_plan_for_keys(state.plan, {desk_only_key})
    assert len(filtered.actions) == 1
    assert any("Desktop daemon" in w for w in filtered.warnings)
    assert not any("CLI daemon" in w for w in filtered.warnings)


@pytest.mark.parametrize("scenario", ["quit", "interrupt", "error"])
def test_posix_terminal_restoration_on_quit_interrupt_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    import termios
    import tty

    class FakeStdin:
        def fileno(self) -> int:
            return 0

    state = _make_rich_state(tmp_path)
    fake_stdout = io.StringIO()
    calls: list[str] = []
    orig_attrs = [1, 2, 3, 4, 5, 6, []]
    orig_handler = signal.getsignal(signal.SIGWINCH) if hasattr(signal, "SIGWINCH") else None

    monkeypatch.setattr("sys.stdin", FakeStdin())
    monkeypatch.setattr("sys.stdout", fake_stdout)
    monkeypatch.setattr("agy_sync.tui._get_terminal_size", lambda: (80, 24))
    monkeypatch.setattr(termios, "tcgetattr", lambda _fd: orig_attrs)
    monkeypatch.setattr(
        termios,
        "tcsetattr",
        lambda _fd, _when, attrs: calls.append(f"tcsetattr:{attrs == orig_attrs}"),
    )
    monkeypatch.setattr(tty, "setraw", lambda _fd: calls.append("setraw"))

    if scenario == "quit":
        monkeypatch.setattr("agy_sync.tui._read_key_posix", lambda _fd, timeout=0.05: "q")
        rc = _run_loop_posix(state)
        assert rc == 0
    elif scenario == "interrupt":
        def _raise_kbd(_fd: int, timeout: float = 0.05) -> str | None:
            raise KeyboardInterrupt

        monkeypatch.setattr("agy_sync.tui._read_key_posix", _raise_kbd)
        rc = _run_loop_posix(state)
        assert rc == 0
    else:
        def _raise_err(*_args: Any, **_kwargs: Any) -> str:
            raise RuntimeError("boom")

        monkeypatch.setattr("agy_sync.tui.render_screen", _raise_err)
        with pytest.raises(RuntimeError, match="boom"):
            _run_loop_posix(state)

    output = fake_stdout.getvalue()
    assert _ALT_SCREEN_ENTER in output
    assert output.endswith(_ALT_SCREEN_EXIT)
    assert "setraw" in calls
    assert "tcsetattr:True" in calls
    if hasattr(signal, "SIGWINCH"):
        assert signal.getsignal(signal.SIGWINCH) == orig_handler


def test_cli_tui_non_tty_bare_help_and_tty_auto_launch(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeStream:
        def __init__(self, tty_flag: bool) -> None:
            self._tty = tty_flag

        def isatty(self) -> bool:
            return self._tty

    monkeypatch.setattr("sys.stdin", FakeStream(False))
    monkeypatch.setattr("sys.stdout", FakeStream(False))

    rc_tui = run_tui(isolated_paths)
    assert rc_tui == 2
    assert "TTY" in capsys.readouterr().err

    rc_cli_tui = main(
        [
            "tui",
            "--cli-dir",
            str(isolated_paths.cli_dir),
            "--app-dir",
            str(isolated_paths.app_dir),
            "--config-dir",
            str(isolated_paths.config_dir),
            "--state-file",
            str(isolated_paths.resolved_state_file()),
        ]
    )
    assert rc_cli_tui == 2
    assert "TTY" in capsys.readouterr().err

    monkeypatch.undo()
    rc_bare_non_tty = main([])
    assert rc_bare_non_tty == 0
    help_out = capsys.readouterr().out
    assert "usage: agy-sync" in help_out

    launched: list[tuple[StorePaths, Direction, str | None]] = []

    def _fake_run_tui(
        paths: StorePaths,
        *,
        direction: Direction = Direction.BIDIRECTIONAL,
        project_override: str | None = None,
    ) -> int:
        launched.append((paths, direction, project_override))
        return 0

    monkeypatch.setattr("sys.stdin", FakeStream(True))
    monkeypatch.setattr("sys.stdout", FakeStream(True))
    monkeypatch.setattr("agy_sync.tui.run_tui", _fake_run_tui)

    rc_bare_tty = main([])
    assert rc_bare_tty == 0
    assert len(launched) == 1
    assert launched[0][1] is Direction.BIDIRECTIONAL
    assert launched[0][2] is None


def test_tui_apply_renders_live_progress_bar_frames(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cli_1 = "b1000000-0000-4000-8000-000000000001"
    cli_2 = "b1000000-0000-4000-8000-000000000002"
    _seed_session(paths, store=StoreKind.CLI, cid=cli_1, title="First Sync Session", step_count=4)
    _seed_session(paths, store=StoreKind.CLI, cid=cli_2, title="Second Sync Session", step_count=6)

    state = load_tui_state(paths, direction=Direction.CLI_TO_DESKTOP)
    assert len(state.plan.actions) == 2
    state.selected_keys.add((Direction.CLI_TO_DESKTOP.value, cli_1))
    state.selected_keys.add((Direction.CLI_TO_DESKTOP.value, cli_2))

    # Open Confirm Apply modal and confirm with 'y'
    assert handle_key(state, "x") is None
    assert state.mode is TuiMode.CONFIRM_APPLY
    cmd = handle_key(state, "y")
    assert cmd == "execute_apply"

    captured_pcts: list[int] = []
    captured_frames: list[str] = []

    def _capture_render(st: TuiState) -> None:
        assert st.mode is TuiMode.APPLYING
        assert st.apply_progress is not None
        # Stray keypresses during APPLYING are safely ignored
        assert handle_key(st, "q") is None
        assert st.mode is TuiMode.APPLYING
        captured_pcts.append(st.apply_progress.percent)
        frame = render_screen(st, 90, 26, color=False)
        captured_frames.append(frame)
        lines = frame.split("\n")
        assert len(lines) == 26
        assert all(visible_width(line) == 90 for line in lines)

    keep = perform_tui_command(state, "execute_apply", on_render=_capture_render)
    assert keep is True
    assert state.mode is TuiMode.RESULT_SUMMARY
    assert state.apply_progress is None
    assert state.last_result is not None
    assert state.last_result.succeeded is True
    assert state.last_result.applied_count == 2

    # Progress emitted multiple live updates monotonically reaching 100%
    assert len(captured_pcts) >= 5
    assert captured_pcts[0] == 0
    assert captured_pcts[-1] == 100
    assert captured_pcts == sorted(captured_pcts)
    assert any("Applying Sync" in f and "█" in f for f in captured_frames)
    assert any("100%" in f for f in captured_frames)


def test_tui_confirm_apply_clone_as_new_toggle(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cli_1 = "c1000000-0000-4000-8000-000000000001"
    _seed_session(paths, store=StoreKind.CLI, cid=cli_1, title="Cloneable Session", step_count=3)

    # First sync normally so the mirror exists and is up-to-date.
    init_plan = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    init_res = execute_sync_plan(init_plan, dry_run=False)
    assert init_res.succeeded is True
    desk_mirror = map_cid(cli_1, Direction.CLI_TO_DESKTOP)

    state = load_tui_state(paths, direction=Direction.BIDIRECTIONAL)
    state.selected_keys = {(Direction.DESKTOP_TO_CLI.value, desk_mirror)}
    assert handle_key(state, "x") is None
    assert state.mode is TuiMode.CONFIRM_APPLY
    assert state.opt_as_new is False
    assert state.effective_writable_actions() == []

    # Toggle [c] Clone as new ON -> now writable as a fresh standalone CLI session.
    assert handle_key(state, "c") is None
    assert state.opt_as_new is True
    assert len(state.effective_writable_actions()) == 1
    modal_frame = render_screen(state, 96, 28, color=False)
    assert "Clone as new" in modal_frame

    cmd = handle_key(state, "y")
    assert cmd == "execute_apply"
    assert perform_tui_command(state, "execute_apply") is True
    assert state.last_result is not None
    assert state.last_result.succeeded is True
    assert state.last_result.applied_count == 1
    cloned_cid = state.last_result.outcomes[0].action.target_session_id
    assert state.last_result.outcomes[0].action.is_clone is True
    assert cloned_cid not in {cli_1, desk_mirror}
    assert (paths.cli_dir / "conversations" / f"{cloned_cid}.db").is_file()


def test_discover_ssh_hosts_parses_config_cleanly(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent_config"
    assert discover_ssh_hosts(missing) == []

    cfg = tmp_path / "ssh_config"
    cfg.write_text(
        "\n".join(
            [
                "# comment line",
                "Host *",
                "    ServerAliveInterval 60",
                "",
                "Host login h1 h2",
                "    User alice",
                "Host h1 *.internal !excluded local gpu?node",
                "    Hostname 10.0.0.1",
                "Host work-box # inline comment",
                "    Hostname 10.0.0.2",
            ]
        ),
        encoding="utf-8",
    )
    assert discover_ssh_hosts(cfg) == ["login", "h1", "h2", "work-box"]


def test_remote_picker_key_navigation_and_render(isolated_paths: StorePaths) -> None:
    state = load_tui_state(isolated_paths, direction=Direction.BIDIRECTIONAL)
    state.ssh_hosts = ("login", "h2")

    assert handle_key(state, "t") is None
    assert state.mode is TuiMode.REMOTE_PICKER
    assert state.picker_host_options() == ["local", "login", "h2"]

    frame = render_screen(state, 96, 26, color=False)
    assert "Remote SSH Transfer Endpoints" in frame
    assert "From Host" in frame

    # Default From Host is first SSH host ("login"); RIGHT cycles to "h2"
    assert state.picker_host_options()[state.picker_src_host_idx] == "login"
    assert handle_key(state, "RIGHT") is None
    assert state.picker_host_options()[state.picker_src_host_idx] == "h2"

    # Move to From Store and toggle cli <-> desktop
    assert handle_key(state, "DOWN") is None
    assert state.picker_focus_row == 1
    initial_src_store = state.picker_src_store
    assert handle_key(state, "SPACE") is None
    assert state.picker_src_store is not initial_src_store

    # Move to To Host -> stay "local"; confirm with ENTER
    assert handle_key(state, "TAB") is None
    assert state.picker_focus_row == 2
    assert handle_key(state, "ENTER") == "connect_remote"
    assert state.mode is TuiMode.BROWSE
    assert state.is_remote_mode is True
    assert state.remote_source == TransferEndpoint(host="h2", store=state.picker_src_store)
    assert state.remote_target == TransferEndpoint(host="local", store=state.picker_dst_store)

    # Direction hotkeys 1/2/3 in remote mode show a helpful banner instead of replanning
    assert handle_key(state, "1") is None
    assert "remote transfer mode" in state.status_banner

    # Re-open picker and press L to return to Local Mode
    assert handle_key(state, "t") is None
    assert state.mode is TuiMode.REMOTE_PICKER
    assert handle_key(state, "L") == "replan"
    assert state.is_remote_mode is False
    assert state.remote_source is None
    assert state.remote_target is None


def test_tui_remote_transfer_e2e_local_to_local_and_subagents_toggle(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    root_cid = "e1000000-0000-4000-8000-000000000001"
    sub_cid = "e1000000-0000-4000-8000-000000000002"
    _seed_session(paths, store=StoreKind.CLI, cid=root_cid, title="Remote TUI Root", step_count=4)
    _seed_session(
        paths,
        store=StoreKind.CLI,
        cid=sub_cid,
        title="Remote TUI Subagent",
        step_count=2,
        parent_cid=root_cid,
    )

    state = load_tui_state(paths, direction=Direction.BIDIRECTIONAL)
    state.remote_source = TransferEndpoint(host="local", store=StoreKind.CLI)
    state.remote_target = TransferEndpoint(host="local", store=StoreKind.DESKTOP)

    app_before = snapshot_tree(paths.app_dir)
    assert perform_tui_command(state, "connect_remote") is True
    assert state.is_remote_mode is True
    assert len(state.plan.actions) == 1
    assert state.plan.actions[0].source_session_id == root_cid
    assert len(state.plan.actions[0].source_tree.descendants) == 1
    assert snapshot_tree(paths.app_dir) == app_before

    # Dry-run in remote mode must perform zero writes
    assert handle_key(state, "d") == "execute_dry_run"
    assert perform_tui_command(state, "execute_dry_run") is True
    assert state.mode is TuiMode.DRY_RUN_PREVIEW
    assert snapshot_tree(paths.app_dir) == app_before
    assert handle_key(state, "ESC") is None

    # Open Confirm Apply modal, toggle [s] Include subagents OFF, and apply
    assert handle_key(state, "x") is None
    assert state.mode is TuiMode.CONFIRM_APPLY
    assert state.opt_include_subagents is True
    assert handle_key(state, "s") is None
    assert state.opt_include_subagents is False
    confirm_frame = render_screen(state, 96, 28, color=False)
    assert "[s] [ ] Include subagents" in confirm_frame

    rendered_applying: list[int] = []

    def _on_render(st: TuiState) -> None:
        if st.mode is TuiMode.APPLYING and st.apply_progress is not None:
            rendered_applying.append(st.apply_progress.percent)
            frame = render_screen(st, 90, 26, color=False)
            assert len(frame.split("\n")) == 26

    assert handle_key(state, "y") == "execute_apply"
    assert perform_tui_command(state, "execute_apply", on_render=_on_render) is True
    assert state.mode is TuiMode.RESULT_SUMMARY
    assert state.last_result is not None
    assert state.last_result.succeeded is True
    assert state.last_result.applied_count == 1
    assert rendered_applying and rendered_applying[-1] == 100

    # Root synced, subagent excluded because opt_include_subagents was OFF
    desktop_dbs = list((paths.app_dir / "conversations").glob("*.db"))
    assert len(desktop_dbs) == 1


def test_cli_tui_remote_from_to_validation_and_forwarding(
    isolated_paths: StorePaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_args = [
        "tui",
        "--cli-dir",
        str(isolated_paths.cli_dir),
        "--app-dir",
        str(isolated_paths.app_dir),
        "--config-dir",
        str(isolated_paths.config_dir),
        "--state-file",
        str(isolated_paths.resolved_state_file()),
    ]
    rc_bad = main([*base_args, "--from", "login:desktop"])
    assert rc_bad == 2
    assert "--from and --to" in capsys.readouterr().err

    captured: dict[str, Any] = {}

    def _fake_run_tui(
        paths: StorePaths,
        *,
        direction: Direction = Direction.BIDIRECTIONAL,
        project_override: str | None = None,
        remote_source: TransferEndpoint | None = None,
        remote_target: TransferEndpoint | None = None,
    ) -> int:
        captured["remote_source"] = remote_source
        captured["remote_target"] = remote_target
        return 0

    import agy_sync.tui as tui_mod

    monkeypatch.setattr(tui_mod, "run_tui", _fake_run_tui)
    rc_ok = main([*base_args, "--from", "login:desktop", "--to", "local:desktop"])
    assert rc_ok == 0
    assert captured["remote_source"] == TransferEndpoint(host="login", store=StoreKind.DESKTOP)
    assert captured["remote_target"] == TransferEndpoint(host="local", store=StoreKind.DESKTOP)
