"""Cross-platform interactive Terminal UI runtime for agy-sync (Python stdlib only)."""

from __future__ import annotations

import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from agy_sync.discovery import discover_projects
from agy_sync.models import (
    ActionKind,
    Direction,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncProgress,
)
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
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


def load_tui_state(
    paths: StorePaths,
    *,
    direction: Direction = Direction.BIDIRECTIONAL,
    project_override: str | None = None,
) -> TuiState:
    """Load initial read-only TUI state from local stores with zero filesystem writes."""
    projects = tuple(discover_projects(paths.config_dir))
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

    if command == "refresh":
        try:
            projects = discover_projects(state.paths.config_dir)
            new_plan = build_sync_plan(
                state.paths,
                state.direction,
                project_override=state.project_override,
            )
            state.apply_new_plan(new_plan, projects=projects)
        except Exception as exc:
            state.status_banner = f"Refresh error: {exc}"
        return True

    if command == "replan":
        try:
            new_plan = build_sync_plan(
                state.paths,
                state.direction,
                project_override=state.project_override,
            )
            state.apply_new_plan(new_plan)
        except Exception as exc:
            state.status_banner = f"Plan error: {exc}"
        return True

    if command == "execute_dry_run":
        try:
            exec_plan = build_execution_plan(state, force=False)
            state.last_result = execute_sync_plan(exec_plan, dry_run=True)
        except Exception as exc:
            state.status_banner = f"Dry-run error: {exc}"
            state.mode = TuiMode.BROWSE
        return True

    if command == "execute_apply":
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
) -> int:
    """Launch the interactive full-screen TUI. Returns 2 if stdin/stdout is not a TTY."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "agy-sync TUI requires an interactive terminal (TTY).\n"
            "Use `agy-sync plan` or `agy-sync sync` for non-interactive output.",
            file=sys.stderr,
        )
        return 2

    state = load_tui_state(paths, direction=direction, project_override=project_override)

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
