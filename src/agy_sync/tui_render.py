"""Pure ANSI frame renderer for the interactive agy-sync TUI."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone

from agy_sync import __version__
from agy_sync.discovery import file_uri_to_path
from agy_sync.models import ActionKind, Direction, StoreKind, SyncAction
from agy_sync.tui_state import (
    FilterKind,
    TuiMode,
    TuiState,
    action_key,
    build_project_choices,
    char_width,
    display_width,
    find_matching_project_choice_index,
    pad_display,
    sanitize_single_line,
    strip_ansi,
    truncate_display,
    visible_width,
    wrap_display,
)

_ANSI_TOKEN_RE = re.compile(r"(\x1b\[[0-9;?]*[ -/]*[@-~])")
_RESET = "\033[0m"
_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


class _Style:
    """Minimal ANSI 16-color palette that cleanly degrades when color is disabled."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, text: str, *codes: str) -> str:
        if not self.enabled or not text or not codes:
            return text
        return f"{''.join(codes)}{text}{_RESET}"

    def bold(self, text: str) -> str:
        return self.wrap(text, "\033[1m")

    def dim(self, text: str) -> str:
        return self.wrap(text, "\033[2m")

    def reverse(self, text: str) -> str:
        return self.wrap(text, "\033[7m")

    def reverse_bold(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[7m")

    def green(self, text: str) -> str:
        return self.wrap(text, "\033[32m")

    def bold_green(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[32m")

    def yellow(self, text: str) -> str:
        return self.wrap(text, "\033[33m")

    def bold_yellow(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[33m")

    def red(self, text: str) -> str:
        return self.wrap(text, "\033[31m")

    def bold_red(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[31m")

    def cyan(self, text: str) -> str:
        return self.wrap(text, "\033[36m")

    def bold_cyan(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[36m")

    def magenta(self, text: str) -> str:
        return self.wrap(text, "\033[35m")

    def bold_magenta(self, text: str) -> str:
        return self.wrap(text, "\033[1m", "\033[35m")

    def border(self, text: str) -> str:
        return self.wrap(text, "\033[90m")

    def accent_border(self, text: str) -> str:
        return self.wrap(text, "\033[36m")


def should_use_color(override: bool | None = None) -> bool:
    """Return True if ANSI styling should be emitted (respects NO_COLOR and TERM=dumb)."""
    if override is not None:
        return override
    if os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("TERM", "").lower() != "dumb"


def ansi_truncate(text: str, max_width: int) -> str:
    """Truncate ANSI-styled text so its visible cell width never exceeds max_width."""
    if max_width <= 0:
        return ""
    if visible_width(text) <= max_width:
        return text

    out: list[str] = []
    used = 0
    saw_ansi = False
    stopped = False

    for token in _ANSI_TOKEN_RE.split(text):
        if not token:
            continue
        if _ANSI_TOKEN_RE.fullmatch(token):
            if not stopped:
                out.append(token)
                saw_ansi = True
            continue
        if stopped:
            continue
        for ch in token:
            cw = char_width(ch)
            if cw == 0:
                if used > 0:
                    out.append(ch)
                continue
            if used + cw > max_width:
                stopped = True
                break
            out.append(ch)
            used += cw

    if saw_ansi:
        out.append(_RESET)
    return "".join(out)


def ansi_pad(text: str, width: int) -> str:
    """Clamp and right-pad an ANSI-styled line to exact visible terminal width."""
    if width <= 0:
        return ""
    clamped = ansi_truncate(text, width)
    vw = visible_width(clamped)
    if vw < width:
        return clamped + (" " * (width - vw))
    return clamped


def _slice_plain_cells(text: str, start: int, end: int) -> str:
    """Extract terminal cells [start, end) from plain text with exact display-width fidelity."""
    target_w = max(0, end - start)
    if target_w == 0:
        return ""

    out: list[str] = []
    col = 0
    for ch in text:
        cw = char_width(ch)
        if cw == 0:
            if start < col <= end and out:
                out.append(ch)
            continue
        ch_start = col
        ch_end = col + cw
        col = ch_end

        if ch_end <= start:
            continue
        if ch_start >= end:
            break
        if ch_start < start and ch_end > start:
            out.append(" ")
            continue
        if ch_end > end:
            out.append(" ")
            break
        out.append(ch)

    result = "".join(out)
    missing = target_w - display_width(result)
    if missing > 0:
        result += " " * missing
    return result


def _badge_plain(action: SyncAction) -> str:
    if action.kind is ActionKind.CREATE:
        return "+CREATE"
    if action.kind is ActionKind.UPDATE:
        return "↩BACK  " if action.is_back_sync else "↑UPDATE"
    if action.kind is ActionKind.CONFLICT:
        return "!CONFL "
    if action.kind is ActionKind.UP_TO_DATE:
        return "✓SYNCED"
    return "−SKIP  "


def _badge_styled(action: SyncAction, s: _Style) -> str:
    label = _badge_plain(action)
    if action.kind is ActionKind.CREATE:
        return s.bold_green(label)
    if action.kind is ActionKind.UPDATE:
        return s.bold_cyan(label) if action.is_back_sync else s.bold_yellow(label)
    if action.kind is ActionKind.CONFLICT:
        return s.bold_red(label)
    if action.kind is ActionKind.UP_TO_DATE:
        return s.dim(label)
    return s.dim(label)


def _direction_short(direction: Direction) -> str:
    if direction is Direction.CLI_TO_DESKTOP:
        return "CLI→Desk"
    if direction is Direction.DESKTOP_TO_CLI:
        return "Desk→CLI"
    return "Both    "


def _direction_long(direction: Direction) -> str:
    if direction is Direction.CLI_TO_DESKTOP:
        return "CLI → Desktop"
    if direction is Direction.DESKTOP_TO_CLI:
        return "Desktop → CLI"
    return "Bidirectional"


def _format_steps(action: SyncAction) -> str:
    steps = action.source_tree.root.step_count
    desc = len(action.source_tree.descendants)
    if desc > 0:
        return f"{steps} +{desc}"
    return str(steps)


def _format_timestamp(action: SyncAction) -> str:
    root = action.source_tree.root
    if root.last_modified_time and not root.last_modified_time.startswith("0001"):
        cleaned = root.last_modified_time.replace("T", " ")
        return cleaned[:16]
    if root.last_modified_ms > 0:
        dt = datetime.fromtimestamp(root.last_modified_ms / 1000.0, tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    return "unknown"


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MB"


def _format_workspace(uri: str) -> str:
    path = file_uri_to_path(uri)
    return str(path) if path is not None else uri


def _box_top(title: str, width: int, s: _Style, *, accent: bool = False) -> str:
    border_fn = s.accent_border if accent else s.border
    if width <= 2:
        return border_fn("─" * width)
    inner = width - 2
    if not title or inner < 4:
        return border_fn(f"╭{'─' * inner}╮")
    max_title_w = inner - 3
    clean_title = truncate_display(title, max_title_w)
    title_w = display_width(clean_title)
    right_dashes = max(0, inner - title_w - 3)
    title_styled = s.bold_cyan(clean_title) if accent else s.bold(clean_title)
    return (
        border_fn("╭─ ")
        + title_styled
        + border_fn(f" {'─' * right_dashes}╮")
    )


def _box_bottom(width: int, s: _Style, *, accent: bool = False, right_hint: str = "") -> str:
    border_fn = s.accent_border if accent else s.border
    if width <= 2:
        return border_fn("─" * width)
    inner = width - 2
    if right_hint and inner > display_width(right_hint) + 4:
        hint_w = display_width(right_hint)
        left_dashes = inner - hint_w - 3
        return border_fn(f"╰{'─' * left_dashes} ") + s.dim(right_hint) + border_fn(" ─╯")
    return border_fn(f"╰{'─' * inner}╯")


def _box_row(content: str, width: int, s: _Style, *, accent: bool = False) -> str:
    border_fn = s.accent_border if accent else s.border
    if width <= 2:
        return ansi_pad(content, width)
    inner = width - 2
    return border_fn("│") + ansi_pad(content, inner) + border_fn("│")


def _render_header(state: TuiState, width: int, s: _Style) -> str:
    plan = state.plan
    daemons = plan.daemon_status

    brand = s.bold_cyan(f" agy-sync v{__version__}")
    if width >= 106:
        desk_pill = (
            s.yellow("Desktop ● running") if daemons.desktop_running else s.dim("Desktop ○ stopped")
        )
        cli_pill = s.yellow("CLI ● running") if daemons.cli_running else s.dim("CLI ○ stopped")
        left = f"{brand}  {s.dim('│')}  {desk_pill}  {cli_pill}"
    else:
        desk_pill = s.yellow("Desk ●") if daemons.desktop_running else s.dim("Desk ○")
        cli_pill = s.yellow("CLI ●") if daemons.cli_running else s.dim("CLI ○")
        left = f"{brand} {s.dim('│')} {desk_pill} {cli_pill}"

    back_sync_updates = sum(
        1 for a in plan.actions if a.kind is ActionKind.UPDATE and a.is_back_sync
    )
    normal_updates = plan.update_count - back_sync_updates

    counts: list[str] = [
        s.bold_green(f"+{plan.create_count}"),
        s.bold_yellow(f"↑{normal_updates}"),
        s.bold_cyan(f"↩{back_sync_updates}"),
    ]
    if plan.conflict_count > 0 or width >= 96:
        conflict_txt = f"!{plan.conflict_count}"
        counts.append(s.bold_red(conflict_txt) if plan.conflict_count > 0 else s.dim(conflict_txt))
    counts.append(s.green(f"✓{plan.up_to_date_count}"))

    if state.selected_keys:
        if s.enabled:
            sel_badge = s.reverse_bold(f" {len(state.selected_keys)} sel ")
        else:
            sel_badge = f"[{len(state.selected_keys)} sel]"
        counts.append(sel_badge)

    right = " ".join(counts) + " "
    left_w = visible_width(left)
    right_w = visible_width(right)

    if left_w + 1 + right_w <= width:
        gap = " " * (width - left_w - right_w)
        return ansi_pad(left + gap + right, width)

    if right_w + 14 <= width:
        left_clamped = ansi_truncate(left, width - right_w - 1)
        gap = " " * max(1, width - visible_width(left_clamped) - right_w)
        return ansi_pad(left_clamped + gap + right, width)

    return ansi_pad(left, width)


def _render_control_strip(state: TuiState, width: int, s: _Style) -> str:
    wide = width >= 106
    parts: list[str] = [""]
    if state.is_remote_mode:
        route = state.remote_route_label()
        if s.enabled:
            parts.append(s.reverse_bold(f" [t] REMOTE: {route} "))
        else:
            parts.append(f"*[t] REMOTE: {route}*")
    else:
        tab_defs = (
            (Direction.BIDIRECTIONAL, "[1] Both"),
            (Direction.CLI_TO_DESKTOP, "[2] CLI→Desktop" if wide else "[2] CLI→Desk"),
            (Direction.DESKTOP_TO_CLI, "[3] Desktop→CLI" if wide else "[3] Desk→CLI"),
        )
        for direction, label in tab_defs:
            active = state.direction is direction
            if active:
                if s.enabled:
                    parts.append(s.reverse_bold(f" {label} "))
                else:
                    parts.append(f"*{label}*")
            else:
                parts.append(s.dim(f" {label} "))
        parts.append(s.dim(" [t] Remote "))

    filter_label = f"[f] {state.filter_kind.label}"
    if state.filter_kind is not FilterKind.ALL:
        filter_pill = s.bold_yellow(filter_label)
    else:
        filter_pill = s.dim(filter_label)
    parts.append(f"{s.dim('│')} {filter_pill}")

    if state.mode is TuiMode.SEARCH:
        search_val = truncate_display(state.search_query, 24)
        search_pill = s.reverse_bold(f" [/] {search_val}_ ")
    elif state.search_query:
        search_val = truncate_display(state.search_query, 20)
        search_pill = s.bold_cyan(f'[/] "{search_val}"')
    else:
        search_pill = s.dim("[/] Search")
    parts.append(f"{s.dim('│')} {search_pill}")

    proj_label = state.project_override_label()
    if proj_label:
        proj_short = truncate_display(proj_label, 18)
        parts.append(f"{s.dim('│')} {s.bold_magenta(f'[p] {proj_short}')}")

    return ansi_pad(" ".join(parts), width)


def _render_session_list(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    if height <= 0:
        return []
    if height == 1:
        return [ansi_pad("Sessions", width)]
    if height == 2:
        return [_box_top("Sessions", width, s), _box_bottom(width, s)]

    visible = state.visible_actions()
    total = len(visible)
    if height == 3:
        state.clamp_cursor(viewport_height=1)
        if total == 0:
            title = "Sessions (0)"
            body_row = f" {s.dim('No sessions match the current filter.')}"
        else:
            current = visible[state.cursor]
            title = f"Sessions ({state.cursor + 1} / {total})"
            chk = "[✓]" if action_key(current) in state.selected_keys else "[ ]"
            badge = _badge_plain(current)
            title_w = max(6, width - 16)
            short_title = truncate_display(sanitize_single_line(current.title), title_w)
            row_txt = f"▸{chk} {badge} {short_title}"
            body_row = s.reverse_bold(row_txt) if s.enabled else row_txt
        return [
            _box_top(title, width, s),
            _box_row(body_row, width, s),
            _box_bottom(width, s),
        ]

    rows_h = height - 3
    state.clamp_cursor(viewport_height=rows_h)

    if total == 0:
        title = "Sessions (0)"
    else:
        start_num = state.scroll_offset + 1
        end_num = min(total, state.scroll_offset + rows_h)
        title = f"Sessions ({start_num}-{end_num} / {total})"

    inner_w = max(1, width - 2)
    show_proj = inner_w >= 58
    proj_w = 14 if inner_w >= 76 else 11
    fixed_w = 1 + 3 + 1 + 7 + 1 + 8 + 1 + 8 + 1
    if show_proj:
        fixed_w += proj_w + 1
    title_w = max(6, inner_w - fixed_w)

    lines: list[str] = [_box_top(title, width, s)]

    hdr_proj = f"{pad_display('Project', proj_w)} " if show_proj else ""
    header_plain = (
        f"     "
        f"{pad_display('Action', 7)} "
        f"{pad_display('Dir', 8)} "
        f"{pad_display('Steps', 8, align='right')} "
        f"{hdr_proj}"
        f"{pad_display('Title', title_w)}"
    )
    lines.append(_box_row(s.dim(header_plain), width, s))

    if total == 0:
        empty_msg = "No sessions match the current filter."
        if state.search_query:
            empty_msg = f'No sessions matching "{state.search_query}". Press Esc to clear.'
        lines.append(_box_row(f"  {s.dim(empty_msg)}", width, s))
        for _ in range(rows_h - 1):
            lines.append(_box_row("", width, s))
        lines.append(_box_bottom(width, s))
        return lines

    window = visible[state.scroll_offset : state.scroll_offset + rows_h]
    for offset, action in enumerate(window):
        idx = state.scroll_offset + offset
        is_cursor = idx == state.cursor
        is_selected = action_key(action) in state.selected_keys

        cursor_mark = "▸" if is_cursor else " "
        chk_plain = "[✓]" if is_selected else "[ ]"
        badge_plain = _badge_plain(action)
        dir_plain = _direction_short(action.direction)
        steps_plain = pad_display(_format_steps(action), 8, align="right")
        proj_name = action.target_project_name or action.target_project_id or "-"
        proj_plain = f"{pad_display(sanitize_single_line(proj_name), proj_w)} " if show_proj else ""
        title_clean = sanitize_single_line(action.title)
        title_plain = pad_display(title_clean, title_w)

        if is_cursor:
            row_plain = (
                f"{cursor_mark}{chk_plain} {badge_plain} {dir_plain} "
                f"{steps_plain} {proj_plain}{title_plain}"
            )
            styled = s.reverse_bold(row_plain) if s.enabled else row_plain
            lines.append(_box_row(styled, width, s))
        else:
            chk_styled = s.bold_cyan(chk_plain) if is_selected else s.dim(chk_plain)
            badge_styled = _badge_styled(action, s)
            dir_styled = (
                s.cyan(dir_plain)
                if action.direction is Direction.CLI_TO_DESKTOP
                else s.magenta(dir_plain)
            )
            steps_styled = s.dim(steps_plain)
            proj_styled = s.dim(proj_plain) if show_proj else ""
            row_styled = (
                f"{cursor_mark}{chk_styled} {badge_styled} {dir_styled} "
                f"{steps_styled} {proj_styled}{title_plain}"
            )
            lines.append(_box_row(row_styled, width, s))

    for _ in range(rows_h - len(window)):
        lines.append(_box_row("", width, s))

    lines.append(_box_bottom(width, s))
    return lines


def _render_inspector(
    state: TuiState,
    width: int,
    height: int,
    s: _Style,
    *,
    compact: bool,
) -> list[str]:
    if height <= 0:
        return []
    if height == 1:
        return [ansi_pad("Inspector", width)]
    if height == 2:
        return [_box_top("Inspector", width, s), _box_bottom(width, s)]

    inner_w = max(1, width - 2)
    body_h = height - 2
    action = state.current_action()

    lines: list[str] = [_box_top("Inspector", width, s)]
    body: list[str] = []

    if action is None:
        body.append(f" {s.dim('No session selected.')}")
    elif compact:
        body.extend(_inspector_compact_lines(state, action, inner_w, body_h, s))
    else:
        body.extend(_inspector_full_lines(state, action, inner_w, s))

    for row in body[:body_h]:
        lines.append(_box_row(row, width, s))
    for _ in range(max(0, body_h - len(body))):
        lines.append(_box_row("", width, s))

    lines.append(_box_bottom(width, s))
    return lines


def _inspector_compact_lines(
    state: TuiState,
    action: SyncAction,
    inner_w: int,
    body_h: int,
    s: _Style,
) -> list[str]:
    out: list[str] = []
    title = sanitize_single_line(action.title)
    back_tag = " [back-sync]" if action.is_back_sync else ""
    badge = _badge_styled(action, s)
    title_budget = max(8, inner_w - 12 - len(back_tag))
    out.append(f" {badge} {s.bold(truncate_display(title, title_budget))}{s.cyan(back_tag)}")

    proj = action.target_project_name or action.target_project_id or "-"
    proj_hint = " [p]" if action.direction is Direction.CLI_TO_DESKTOP else ""
    src_s = action.source_session_id[:8]
    dst_s = action.target_session_id[:8]
    steps = action.source_tree.root.step_count
    desc = len(action.source_tree.descendants)
    sub_str = f" (+{desc} sub)" if desc else ""
    meta = (
        f" {s.dim('IDs:')} {src_s}→{dst_s}  "
        f"{s.dim('Steps:')} {steps}{sub_str}  "
        f"{s.dim('Project:')} {proj}{s.dim(proj_hint)}"
    )
    out.append(meta)

    reason_text = sanitize_single_line(action.reason)
    out.append(f" {s.dim('Reason:')} {truncate_display(reason_text, max(10, inner_w - 9))}")

    if action.warnings:
        warn_text = sanitize_single_line(action.warnings[0])
        warn_short = truncate_display(warn_text, max(10, inner_w - 4))
        out.append(f" {s.bold_yellow('!')} {s.yellow(warn_short)}")
    elif action.source_tree.root.workspace_uris and body_h >= 4:
        ws = _format_workspace(action.source_tree.root.workspace_uris[0])
        out.append(f" {s.dim('Workspace:')} {truncate_display(ws, max(10, inner_w - 12))}")
    elif state.project_override_label() and body_h >= 4:
        out.append(f" {s.dim('Override:')} {s.magenta(state.project_override_label())}")

    return out


def _inspector_full_lines(
    state: TuiState,
    action: SyncAction,
    inner_w: int,
    s: _Style,
) -> list[str]:
    out: list[str] = []
    pad_w = max(8, inner_w - 2)

    title_lines = wrap_display(sanitize_single_line(action.title), pad_w)[:3]
    for tl in title_lines:
        out.append(f" {s.bold(tl)}")

    out.append("")

    back_tag = f" {s.bold_cyan('[back-sync]')}" if action.is_back_sync else ""
    out.append(f" {_badge_styled(action, s)}  {_direction_long(action.direction)}{back_tag}")

    steps = action.source_tree.root.step_count
    desc = len(action.source_tree.descendants)
    mod_str = _format_timestamp(action)
    out.append(f" {s.dim('Steps:')} {steps}   {s.dim('Subagents:')} {desc}")
    out.append(f" {s.dim('Updated:')} {mod_str}")

    out.append("")

    src_label = f"Source ({action.source_store.value.upper()}):"
    dst_label = f"Target ({action.target_store.value.upper()}):"
    out.append(f" {s.dim(src_label)}")
    out.append(f"   {truncate_display(action.source_session_id, max(8, inner_w - 4))}")
    out.append(f" {s.dim(dst_label)}")
    out.append(f"   {truncate_display(action.target_session_id, max(8, inner_w - 4))}")

    out.append("")

    proj_name = action.target_project_name or action.target_project_id or "(none)"
    override_note = f" {s.magenta('[override]')}" if (
        state.project_override is not None and action.direction is Direction.CLI_TO_DESKTOP
    ) else ""
    out.append(f" {s.dim('Target Project:')}")
    out.append(f"   {truncate_display(proj_name, max(8, inner_w - 4))}{override_note}")
    if action.direction is Direction.CLI_TO_DESKTOP:
        out.append(f"   {s.dim('Press [p] to change target project')}")

    uris = action.source_tree.root.workspace_uris
    if uris:
        out.append("")
        out.append(f" {s.dim('Workspace URIs:')}")
        for uri in uris[:3]:
            ws = _format_workspace(uri)
            for wl in wrap_display(ws, max(8, inner_w - 4))[:2]:
                out.append(f"   {wl}")
        if len(uris) > 3:
            out.append(f"   {s.dim(f'+{len(uris) - 3} more...')}")

    out.append("")
    out.append(f" {s.dim('Reason:')}")
    for rl in wrap_display(sanitize_single_line(action.reason), max(8, inner_w - 4))[:4]:
        out.append(f"   {rl}")

    if action.warnings:
        out.append("")
        out.append(f" {s.bold_yellow('Warnings:')}")
        for warn in action.warnings:
            wrapped = wrap_display(sanitize_single_line(warn), max(8, inner_w - 5))[:3]
            for idx, wl in enumerate(wrapped):
                prefix = "! " if idx == 0 else "  "
                out.append(f"   {s.yellow(f'{prefix}{wl}')}")

    return out


def _render_status_bar(state: TuiState, width: int, s: _Style) -> str:
    if state.status_banner:
        return ansi_pad(f" {s.cyan('•')} {state.status_banner}", width)
    if state.plan.warnings:
        warn = sanitize_single_line(state.plan.warnings[0])
        return ansi_pad(f" {s.bold_yellow('!')} {s.yellow(warn)}", width)
    if state.selected_keys:
        hint = (
            f"{len(state.selected_keys)} selected · "
            "Press [d] for dry-run preview or [x] to confirm apply"
        )
        return ansi_pad(f" {s.dim(hint)}", width)
    return ansi_pad(
        f" {s.dim('Dry-run by default · Space select · d dry-run preview · x apply · ? help')}",
        width,
    )


def _render_footer(state: TuiState, width: int, s: _Style) -> str:
    if state.mode is TuiMode.SEARCH:
        items = [("Type", "Filter"), ("↑↓", "Move"), ("Enter", "Keep"), ("Esc", "Clear")]
    elif state.mode is TuiMode.PROJECT_PICKER:
        items = [("↑↓/jk", "Move"), ("Enter", "Select project"), ("Esc", "Cancel")]
    elif state.mode is TuiMode.REMOTE_PICKER:
        items = [
            ("↑↓/jk", "Row"),
            ("←→/Space", "Cycle"),
            ("Enter", "Connect"),
            ("L", "Local mode"),
            ("Esc", "Cancel"),
        ]
    elif state.mode is TuiMode.DRY_RUN_PREVIEW:
        items = [("↑↓/jk", "Scroll"), ("x", "Apply"), ("Enter/Esc", "Close")]
    elif state.mode is TuiMode.CONFIRM_APPLY:
        items = [
            ("l", "Live RPC"),
            ("w", "Allow Live"),
            ("F", "Force"),
            ("c", "Clone new"),
        ]
        if state.is_remote_mode:
            items.append(("s", "Subagents"))
        items.extend(
            [
                ("b", "Backup"),
                ("y", "Confirm"),
                ("Esc", "Cancel"),
            ]
        )
    elif state.mode is TuiMode.APPLYING:
        items = [("Syncing", "Please wait — writing safely via WAL-safe backup")]
    elif state.mode is TuiMode.RESULT_SUMMARY:
        items = [("↑↓/jk", "Scroll"), ("Enter/Esc", "Return & Refresh")]
    elif state.mode is TuiMode.HELP:
        items = [("↑↓/jk", "Scroll"), ("?/Esc", "Close")]
    elif width >= 106:
        items = [
            ("↑↓/jk", "Move"),
            ("Space", "Select"),
            ("a", "All"),
            ("1/2/3", "Dir"),
            ("f", "Filter"),
            ("/", "Search"),
            ("p", "Project"),
            ("t", "Remote"),
            ("d", "Dry-run"),
            ("x", "Apply"),
            ("r", "Refresh"),
            ("?", "Help"),
            ("q", "Quit"),
        ]
    else:
        items = [
            ("↑↓", "Nav"),
            ("Spc", "Sel"),
            ("a", "All"),
            ("1-3", "Dir"),
            ("f", "Flt"),
            ("/", "Find"),
            ("p", "Prj"),
            ("t", "Rem"),
            ("d", "Dry"),
            ("x", "Sync"),
            ("?", "Hlp"),
            ("q", "Quit"),
        ]

    sep = "  " if width >= 106 else " "
    sep_len = len(sep)
    segments: list[str] = []
    used = 1
    for key_lbl, desc in items:
        seg_plain = f"{key_lbl} {desc}" if width >= 92 else f"{key_lbl}:{desc}"
        seg_w = display_width(seg_plain)
        gap_w = sep_len if segments else 0
        if used + gap_w + seg_w > width:
            break
        if width >= 92:
            segments.append(f"{s.bold_cyan(key_lbl)} {s.dim(desc)}")
        else:
            segments.append(f"{s.bold_cyan(key_lbl)}{s.dim(f':{desc}')}")
        used += gap_w + seg_w

    return ansi_pad(" " + sep.join(segments), width)


def _overlay_modal(
    bg_lines: list[str],
    modal_lines: list[str],
    width: int,
    height: int,
    s: _Style,
) -> list[str]:
    dimmed_bg = [strip_ansi(line) for line in bg_lines]
    modal_h = len(modal_lines)
    modal_w = visible_width(modal_lines[0]) if modal_lines else 0

    top = max(0, (height - modal_h) // 2)
    left = max(0, (width - modal_w) // 2)

    out: list[str] = []
    for row_idx in range(height):
        bg_plain = dimmed_bg[row_idx] if row_idx < len(dimmed_bg) else ""
        if top <= row_idx < top + modal_h:
            m_line = modal_lines[row_idx - top]
            left_bg = _slice_plain_cells(bg_plain, 0, left)
            right_bg = _slice_plain_cells(bg_plain, left + modal_w, width)
            composed = s.dim(left_bg) + m_line + s.dim(right_bg)
            out.append(ansi_pad(composed, width))
        else:
            out.append(ansi_pad(s.dim(pad_display(bg_plain, width)), width))
    return out


def _render_project_picker_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    choices = build_project_choices(state.projects)
    modal_w = max(36, min(width - 4, 74))
    inner_w = modal_w - 2
    max_modal_h = max(8, height - 4)
    list_h = max(1, min(len(choices), max_modal_h - 5))
    modal_h = list_h + 5

    cur = max(0, min(state.modal_cursor, max(0, len(choices) - 1)))
    state.modal_cursor = cur
    if cur < state.modal_scroll:
        state.modal_scroll = cur
    elif cur >= state.modal_scroll + list_h:
        state.modal_scroll = cur - list_h + 1
    state.modal_scroll = max(0, min(state.modal_scroll, max(0, len(choices) - list_h)))

    lines: list[str] = [_box_top("Select Target Desktop Project", modal_w, s, accent=True)]
    lines.append(
        _box_row(
            f" {s.dim('Choose a Desktop project for CLI → Desktop sessions:')}",
            modal_w,
            s,
            accent=True,
        )
    )

    active_idx = find_matching_project_choice_index(choices, state.project_override)
    window = choices[state.modal_scroll : state.modal_scroll + list_h]
    label_w = max(16, min(28, inner_w // 2 - 4))
    detail_w = max(8, inner_w - label_w - 9)

    for offset, choice in enumerate(window):
        idx = state.modal_scroll + offset
        is_cur = idx == cur
        is_active = idx == active_idx
        mark = "▸" if is_cur else " "
        dot = "(●)" if is_active else "( )"
        lbl = pad_display(sanitize_single_line(choice.label), label_w)
        det = truncate_display(sanitize_single_line(choice.detail), detail_w)
        if is_cur:
            row = f" {mark} {dot} {lbl} {det}"
            styled_row = s.reverse_bold(row) if s.enabled else row
            lines.append(_box_row(styled_row, modal_w, s, accent=True))
        else:
            dot_s = s.bold_cyan(dot) if is_active else s.dim(dot)
            lines.append(
                _box_row(f" {mark} {dot_s} {lbl} {s.dim(det)}", modal_w, s, accent=True)
            )

    lines.append(_box_row("", modal_w, s, accent=True))
    hint = (
        f" {s.bold_cyan('Enter')} {s.dim('Apply override')}   "
        f"{s.bold_cyan('Esc')} {s.dim('Cancel')}"
    )
    lines.append(_box_row(hint, modal_w, s, accent=True))

    scroll_hint = (
        f"{state.modal_scroll + 1}-{state.modal_scroll + len(window)} / {len(choices)}"
        if len(choices) > list_h
        else ""
    )
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=scroll_hint))
    return lines[:modal_h]


def _count_summary(actions: list[SyncAction]) -> tuple[int, int, int, int, int, int]:
    creates = sum(1 for a in actions if a.kind is ActionKind.CREATE)
    back_syncs = sum(1 for a in actions if a.kind is ActionKind.UPDATE and a.is_back_sync)
    updates = sum(1 for a in actions if a.kind is ActionKind.UPDATE and not a.is_back_sync)
    conflicts = sum(1 for a in actions if a.kind is ActionKind.CONFLICT)
    synced = sum(1 for a in actions if a.kind is ActionKind.UP_TO_DATE)
    skips = sum(1 for a in actions if a.kind is ActionKind.SKIP)
    return creates, updates, back_syncs, conflicts, synced, skips


def _render_dry_run_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    targets = state.target_actions()
    modal_w = max(44, min(width - 4, 86))
    inner_w = modal_w - 2
    max_modal_h = max(10, height - 4)

    creates, updates, back_syncs, conflicts, synced, skips = _count_summary(targets)
    scope = (
        f"Selected {len(targets)} session(s)"
        if state.selected_keys
        else "Highlighted session (none explicitly selected)"
    )

    body: list[str] = [
        f" {s.bold_green('ZERO WRITES')} {s.dim('— Read-only dry-run preview')}",
        f" {s.dim('Scope:')} {scope}",
        (
            f" {s.bold_green(f'+{creates} create')}  "
            f"{s.bold_yellow(f'↑{updates} update')}  "
            f"{s.bold_cyan(f'↩{back_syncs} back-sync')}  "
            f"{s.bold_red(f'!{conflicts} conflict')}  "
            f"{s.dim(f'✓{synced} synced  −{skips} skip')}"
        ),
        f" {s.dim('─' * max(10, inner_w - 2))}",
    ]

    item_lines: list[str] = []
    for action in targets:
        badge = _badge_styled(action, s)
        arrow = _direction_short(action.direction)
        src_s = action.source_session_id[:8]
        dst_s = action.target_session_id[:8]
        title_w = max(8, inner_w - 39)
        title = truncate_display(sanitize_single_line(action.title), title_w)
        item_lines.append(f" {badge} {arrow} {s.dim(f'{src_s}→{dst_s}')} {title}")
        if action.kind in (ActionKind.CONFLICT, ActionKind.SKIP) or action.is_back_sync:
            reason = truncate_display(sanitize_single_line(action.reason), max(10, inner_w - 11))
            item_lines.append(f"          {s.dim(f'reason: {reason}')}")
        for warn in action.warnings:
            w_txt = truncate_display(sanitize_single_line(warn), max(10, inner_w - 12))
            item_lines.append(f"          {s.yellow(f'! {w_txt}')}")

    footer_lines = [
        "",
        (
            f" {s.bold_cyan('x')} {s.dim('Proceed to Apply')}   "
            f"{s.bold_cyan('Enter/Esc')} {s.dim('Close')}"
        ),
    ]

    avail_items = max(2, max_modal_h - 2 - len(body) - len(footer_lines))
    max_scroll = max(0, len(item_lines) - avail_items)
    state.modal_scroll = max(0, min(state.modal_scroll, max_scroll))
    visible_items = item_lines[state.modal_scroll : state.modal_scroll + avail_items]

    lines: list[str] = [_box_top("Dry-Run Preview (Zero Writes)", modal_w, s, accent=True)]
    for row in body:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in visible_items:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in footer_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))

    end_line = state.modal_scroll + len(visible_items)
    scroll_hint = (
        f"lines {state.modal_scroll + 1}-{end_line}/{len(item_lines)}"
        if len(item_lines) > avail_items
        else ""
    )
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=scroll_hint))
    return lines


def _render_confirm_apply_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    targets = state.target_actions()
    writable = state.effective_writable_actions(targets)
    modal_w = max(46, min(width - 4, 84))
    inner_w = modal_w - 2
    max_modal_h = max(12, height - 2)

    creates, updates, back_syncs, conflicts, synced, skips = _count_summary(targets)
    daemons = state.plan.daemon_status
    needs_desktop = any(a.target_store is StoreKind.DESKTOP for a in writable)
    needs_cli = any(a.target_store is StoreKind.CLI for a in writable)

    header_lines: list[str] = [
        (
            f" {s.bold(f'Sessions to write: {len(writable)}')} "
            f"{s.dim(f'(of {len(targets)} targeted)')}"
        ),
        (
            f" {s.bold_green(f'+{creates} create')}  "
            f"{s.bold_yellow(f'↑{updates} update')}  "
            f"{s.bold_cyan(f'↩{back_syncs} back-sync')}  "
            f"{s.bold_red(f'!{conflicts} conflict')}  "
            f"{s.dim(f'✓{synced} synced  −{skips} skip')}"
        ),
    ]

    toggle_lines: list[str] = [
        f" {s.dim('─' * max(10, inner_w - 2))}",
        f" {s.bold('Safety Options:')}",
        _toggle_row(
            "l",
            state.opt_live_rpc,
            "Live RPC (Desktop)",
            "Desktop running" if daemons.desktop_running else "Desktop stopped",
            s,
        ),
        _toggle_row(
            "w",
            state.opt_allow_live,
            "Allow Live CLI",
            "CLI running" if daemons.cli_running else "CLI stopped",
            s,
        ),
        _toggle_row(
            "F",
            state.opt_force,
            "Force overwrite",
            "overwrite conflicts & re-sync up-to-date",
            s,
        ),
        _toggle_row(
            "c",
            state.opt_as_new,
            "Clone as new",
            "create standalone copy with fresh UUIDs",
            s,
        ),
        *(
            [
                _toggle_row(
                    "s",
                    state.opt_include_subagents,
                    "Include subagents",
                    "off = root only (faster over SSH)",
                    s,
                )
            ]
            if state.is_remote_mode
            else []
        ),
        _toggle_row(
            "b",
            state.opt_backup,
            "Pre-write backup",
            "snapshot indexes & updated DBs before write",
            s,
        ),
    ]

    warn_lines: list[str] = []
    if needs_desktop and daemons.desktop_running and not state.opt_live_rpc:
        msg = "Desktop daemon is running — enable [l] Live RPC or quit Desktop"
        warn_lines.append(f" {s.bold_red('!')} {s.red(msg)}")
    if needs_cli and daemons.cli_running and not state.opt_allow_live:
        msg = "CLI daemon is running — enable [w] Allow Live CLI or exit agy"
        warn_lines.append(f" {s.bold_red('!')} {s.red(msg)}")
    if conflicts > 0 and not state.opt_force:
        msg = f"{conflicts} conflict(s) will be skipped unless [F] Force is enabled"
        warn_lines.append(f" {s.bold_yellow('!')} {s.yellow(msg)}")
    elif conflicts > 0 and state.opt_force:
        msg = "Force enabled: diverged mirrors will be overwritten!"
        warn_lines.append(f" {s.bold_yellow('!')} {s.yellow(msg)}")
    if not writable:
        msg = "No writable sessions (toggle [F] Force to re-sync/overwrite)"
        warn_lines.append(f" {s.bold_yellow('!')} {s.yellow(msg)}")

    footer_lines: list[str] = [
        f" {s.dim('─' * max(10, inner_w - 2))}",
        (
            f" {s.bold_green('[y] Confirm & Apply')}     "
            f"{s.bold_red('[Esc] Cancel')}"
        ),
    ]

    fixed_rows = 2 + len(header_lines) + len(toggle_lines) + len(warn_lines) + len(footer_lines)
    preview_slots = max(0, min(len(targets), max_modal_h - fixed_rows))

    preview_lines: list[str] = []
    if preview_slots > 0:
        max_scroll = max(0, len(targets) - preview_slots)
        state.modal_scroll = max(0, min(state.modal_scroll, max_scroll))
        for action in targets[state.modal_scroll : state.modal_scroll + preview_slots]:
            badge = _badge_styled(action, s)
            arrow = _direction_short(action.direction)
            title = truncate_display(sanitize_single_line(action.title), max(8, inner_w - 22))
            preview_lines.append(f"   {badge} {arrow} {title}")

    lines: list[str] = [_box_top("Confirm Apply Sync", modal_w, s, accent=True)]
    for row in header_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in preview_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in toggle_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in warn_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in footer_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))

    end_preview = state.modal_scroll + len(preview_lines)
    scroll_hint = (
        f"sessions {state.modal_scroll + 1}-{end_preview}/{len(targets)}"
        if preview_slots > 0 and len(targets) > preview_slots
        else ""
    )
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=scroll_hint))
    return lines


def _toggle_row(key: str, enabled: bool, label: str, note: str, s: _Style) -> str:
    chk = s.bold_green("[✓]") if enabled else s.dim("[ ]")
    return f"   {s.bold_cyan(f'[{key}]')} {chk} {pad_display(label, 20)} {s.dim(note)}"


def _render_result_summary_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    result = state.last_result
    modal_w = max(44, min(width - 4, 86))
    inner_w = modal_w - 2
    max_modal_h = max(10, height - 4)

    if result is None:
        title = "Sync Result"
        header_lines = [f" {s.dim('No sync execution result recorded.')}"]
        item_lines: list[str] = []
    elif result.blocked_reason:
        title = "Sync Blocked"
        header_lines = [
            f" {s.bold_red('BLOCKED — Zero files written')}",
            "",
            *[
                f" {s.red(wl)}"
                for wl in wrap_display(result.blocked_reason, max(12, inner_w - 2))
            ],
        ]
        item_lines = []
    else:
        total_bytes = sum(o.bytes_written for o in result.outcomes)
        title = "Sync Complete" if result.succeeded else "Sync Completed with Errors"
        status_pill = (
            s.bold_green(f"Succeeded: {result.applied_count}")
            if result.failed_count == 0
            else s.bold_yellow(f"Succeeded: {result.applied_count}")
        )
        fail_pill = (
            s.bold_red(f"Failed: {result.failed_count}")
            if result.failed_count > 0
            else s.dim("Failed: 0")
        )
        header_lines = [
            f" {status_pill}   {fail_pill}   {s.dim('Written:')} {_format_bytes(total_bytes)}",
        ]
        if state.opt_backup and result.applied_count > 0:
            bdir = truncate_display(
                str(state.paths.resolved_backup_dir()), max(12, inner_w - 14)
            )
            header_lines.append(f" {s.dim('Backups:')} {bdir}")
        header_lines.append(f" {s.dim('─' * max(10, inner_w - 2))}")

        item_lines = []
        if not result.outcomes:
            item_lines.append(f" {s.dim('No writable sessions were executed.')}")
        for outcome in result.outcomes:
            mark = s.bold_green("✓") if outcome.success else s.bold_red("✗")
            badge = _badge_styled(outcome.action, s)
            arrow = _direction_short(outcome.action.direction)
            size_s = _format_bytes(outcome.bytes_written) if outcome.success else "error"
            title_w = max(8, inner_w - 31)
            t_str = truncate_display(sanitize_single_line(outcome.action.title), title_w)
            item_lines.append(f" {mark} {badge} {arrow} {t_str} {s.dim(size_s)}")
            if outcome.error:
                err_clean = sanitize_single_line(outcome.error)
                err_txt = truncate_display(err_clean, max(10, inner_w - 6))
                item_lines.append(f"     {s.red(err_txt)}")

    footer_lines = [
        "",
        f" {s.bold_cyan('[Enter] / [Esc]')} {s.dim('Return to browser & refresh plan')}",
    ]

    avail = max(1, max_modal_h - 2 - len(header_lines) - len(footer_lines))
    max_scroll = max(0, len(item_lines) - avail)
    state.modal_scroll = max(0, min(state.modal_scroll, max_scroll))
    visible_items = item_lines[state.modal_scroll : state.modal_scroll + avail]

    lines: list[str] = [_box_top(title, modal_w, s, accent=True)]
    for row in header_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in visible_items:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in footer_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))

    scroll_hint = (
        f"{state.modal_scroll + 1}-{state.modal_scroll + len(visible_items)}/{len(item_lines)}"
        if len(item_lines) > avail
        else ""
    )
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=scroll_hint))
    return lines


def _render_applying_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    modal_w = max(46, min(width - 4, 80))
    inner_w = modal_w - 2
    max_modal_h = max(9, height - 4)

    prog = state.apply_progress
    spinner = _SPINNER_FRAMES[state.progress_tick % len(_SPINNER_FRAMES)]

    if prog is None:
        pct = 0
        done_a, total_a = 0, 0
        done_n, total_n = 0, 0
        written = 0
        ok_cnt, fail_cnt = 0, 0
        stage = "Preparing sync..."
        current = None
        recent: tuple[tuple[bool, str], ...] = ()
    else:
        pct = prog.percent
        done_a, total_a = prog.completed_actions, prog.total_actions
        done_n, total_n = prog.completed_nodes, prog.total_nodes
        written = prog.bytes_written
        ok_cnt, fail_cnt = prog.succeeded_count, prog.failed_count
        stage = prog.stage or "Syncing..."
        current = prog.current_action
        recent = prog.recent_items

    bar_w = max(12, inner_w - 14)
    filled = int(round(bar_w * pct / 100))
    filled = max(0, min(bar_w, filled))
    empty = bar_w - filled
    bar_str = f"{s.bold_green('█' * filled)}{s.dim('░' * empty)}"
    pct_str = s.bold_cyan(f"{pct:3d}%")

    stats_parts = [
        f"Sessions {s.bold(f'{done_a}/{total_a}')}",
        f"Nodes {s.bold(f'{done_n}/{total_n}')}",
        f"Written {s.bold(_format_bytes(written))}",
        f"OK {s.bold_green(str(ok_cnt))}",
    ]
    if fail_cnt > 0:
        stats_parts.append(f"Fail {s.bold_red(str(fail_cnt))}")

    header_lines: list[str] = [
        f" {s.bold_cyan(spinner)} [{bar_str}] {pct_str}",
        f" {' · '.join(stats_parts)}",
        "",
    ]

    if current is not None:
        arrow = "CLI→Desk" if current.direction is Direction.CLI_TO_DESKTOP else "Desk→CLI"
        title_clean = sanitize_single_line(current.title or "(untitled)")
        cur_budget = max(12, inner_w - 22)
        header_lines.append(
            f" {s.dim('Current:')} {s.cyan(arrow)} {s.bold(current.source_session_id[:8])} "
            f"{truncate_display(title_clean, cur_budget)}"
        )
    else:
        header_lines.append(f" {s.dim('Current:')} {s.dim('Finalizing...')}")

    stage_budget = max(12, inner_w - 10)
    stage_text = truncate_display(sanitize_single_line(stage), stage_budget)
    header_lines.append(f" {s.dim('Stage:  ')} {stage_text}")

    footer_lines = [
        f" {s.dim('Applying safely via WAL-safe sqlite3.backup() — please wait...')}",
    ]

    avail_recent = max(0, max_modal_h - 2 - len(header_lines) - len(footer_lines) - 1)
    recent_lines: list[str] = []
    if avail_recent > 0 and recent:
        recent_lines.append("")
        shown = recent[-avail_recent:]
        item_budget = max(12, inner_w - 5)
        for ok, label in shown:
            mark = s.bold_green("✓") if ok else s.bold_red("✗")
            clean_lbl = truncate_display(sanitize_single_line(label), item_budget)
            recent_lines.append(f" {mark} {clean_lbl}")

    lines: list[str] = [_box_top("Applying Sync", modal_w, s, accent=True)]
    for row in header_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in recent_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in footer_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=f"{pct}%"))
    return lines


def _render_remote_picker_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    modal_w = max(44, min(width - 4, 76))
    inner_w = modal_w - 2
    hosts = state.picker_host_options()
    src_host = hosts[state.picker_src_host_idx % len(hosts)]
    dst_host = hosts[state.picker_dst_host_idx % len(hosts)]
    route_str = (
        f"{src_host}:{state.picker_src_store.value} → "
        f"{dst_host}:{state.picker_dst_store.value}"
    )

    rows_data = [
        ("From Host", f"< {src_host} >", f"{len(hosts)} host(s) from ~/.ssh/config"),
        ("From Store", f"< {state.picker_src_store.value} >", "cli or desktop"),
        ("To Host", f"< {dst_host} >", "local or SSH host"),
        ("To Store", f"< {state.picker_dst_store.value} >", "cli or desktop"),
    ]

    body_lines: list[str] = [
        f" {s.dim('Select source & target endpoints (uses --manifest-only for fast load):')}",
        "",
    ]
    for idx, (label, value, hint) in enumerate(rows_data):
        focused = idx == state.picker_focus_row
        marker = s.bold_cyan("▸") if focused else " "
        val_txt = s.reverse_bold(f" {value} ") if focused and s.enabled else s.bold_cyan(value)
        if focused:
            row_txt = f" {marker} {s.bold(pad_display(label, 12))} {val_txt}  {s.dim(hint)}"
        else:
            row_txt = f" {marker} {pad_display(label, 12)} {val_txt}  {s.dim(hint)}"
        body_lines.append(row_txt)

    body_lines.extend(
        [
            "",
            f" {s.dim('─' * max(10, inner_w - 2))}",
            f" {s.dim('Route:')} {s.bold_green(route_str)}",
            "",
            (
                f" {s.bold_green('[Enter] Connect & Load')}   "
                f"{s.bold_yellow('[L] Local Mode')}   "
                f"{s.bold_red('[Esc] Cancel')}"
            ),
        ]
    )

    lines: list[str] = [_box_top("Remote SSH Transfer Endpoints", modal_w, s, accent=True)]
    for row in body_lines[: max(6, height - 6)]:
        lines.append(_box_row(row, modal_w, s, accent=True))
    lines.append(_box_bottom(modal_w, s, accent=True))
    return lines


def _render_help_modal(state: TuiState, width: int, height: int, s: _Style) -> list[str]:
    modal_w = max(44, min(width - 4, 72))
    max_modal_h = max(10, height - 4)

    entries: list[tuple[str, str]] = [
        ("Navigation", ""),
        ("↑ / ↓  or  k / j", "Move highlight up / down"),
        ("PgUp / PgDn", "Scroll session list by page"),
        ("Home / End  (g / G)", "Jump to first / last session"),
        ("", ""),
        ("Selection & Filters", ""),
        ("Space", "Toggle selection on highlighted session"),
        ("a", "Select / deselect all actionable visible rows"),
        ("c / Esc", "Clear selection (or active search)"),
        ("1 / 2 / 3", "Switch direction: Both / CLI→Desktop / Desktop→CLI"),
        ("f  or  Tab", "Cycle filter: All / Actionable / Back-sync / Synced"),
        ("/", "Live search by title, UUID, project, or workspace"),
        ("p", "Open Desktop Project Picker override"),
        ("t", "Open Remote SSH Transfer endpoint picker"),
        ("", ""),
        ("Planning & Sync", ""),
        ("d  or  Enter", "Open Dry-Run Preview (guaranteed zero writes)"),
        ("x", "Open Confirm Apply modal with safety toggles"),
        ("r  or  Ctrl+L", "Re-scan stores, daemons, and refresh plan"),
        ("?  or  h", "Toggle this help overlay"),
        ("q  or  Ctrl+C", "Quit agy-sync TUI"),
    ]

    rendered_entries: list[str] = []
    key_w = 21
    for k_txt, desc in entries:
        if not k_txt and not desc:
            rendered_entries.append("")
        elif not desc:
            rendered_entries.append(f" {s.bold_yellow(k_txt)}")
        else:
            rendered_entries.append(f"   {s.bold_cyan(pad_display(k_txt, key_w))} {desc}")

    footer_lines = [
        "",
        f" {s.bold_cyan('? / Esc / Enter')} {s.dim('Close help')}",
    ]

    avail = max(3, max_modal_h - 2 - len(footer_lines))
    max_scroll = max(0, len(rendered_entries) - avail)
    state.modal_scroll = max(0, min(state.modal_scroll, max_scroll))
    visible_entries = rendered_entries[state.modal_scroll : state.modal_scroll + avail]

    lines: list[str] = [_box_top("agy-sync Keyboard Shortcuts", modal_w, s, accent=True)]
    for row in visible_entries:
        lines.append(_box_row(row, modal_w, s, accent=True))
    for row in footer_lines:
        lines.append(_box_row(row, modal_w, s, accent=True))

    end_entry = state.modal_scroll + len(visible_entries)
    scroll_hint = (
        f"{state.modal_scroll + 1}-{end_entry}/{len(rendered_entries)}"
        if len(rendered_entries) > avail
        else ""
    )
    lines.append(_box_bottom(modal_w, s, accent=True, right_hint=scroll_hint))
    return lines


def render_screen(
    state: TuiState,
    width: int,
    height: int,
    *,
    color: bool | None = None,
) -> str:
    """Render the complete TUI screen frame as a newline-joined string of exact (width x height)."""
    if width <= 0 or height <= 0:
        return ""

    s = _Style(should_use_color(color))
    lines: list[str] = []

    if height >= 1:
        lines.append(_render_header(state, width, s))
    if height >= 2:
        lines.append(_render_control_strip(state, width, s))

    main_h = max(0, height - 4)
    if main_h > 0:
        if width >= 106 and main_h >= 6:
            left_w = max(62, int(width * 0.62))
            right_w = width - left_w
            left_lines = _render_session_list(state, left_w, main_h, s)
            right_lines = _render_inspector(state, right_w, main_h, s, compact=False)
            for l_row, r_row in zip(left_lines, right_lines, strict=True):
                lines.append(l_row + r_row)
        elif main_h >= 8:
            insp_h = min(7, max(4, main_h // 3))
            list_h = main_h - insp_h
            lines.extend(_render_session_list(state, width, list_h, s))
            lines.extend(_render_inspector(state, width, insp_h, s, compact=True))
        else:
            lines.extend(_render_session_list(state, width, main_h, s))

    if height >= 3:
        lines.append(_render_status_bar(state, width, s))
    if height >= 4:
        lines.append(_render_footer(state, width, s))

    while len(lines) < height:
        lines.append(" " * width)
    lines = [ansi_pad(line, width) for line in lines[:height]]

    if state.mode is TuiMode.PROJECT_PICKER:
        modal = _render_project_picker_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.REMOTE_PICKER:
        modal = _render_remote_picker_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.DRY_RUN_PREVIEW:
        modal = _render_dry_run_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.CONFIRM_APPLY:
        modal = _render_confirm_apply_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.APPLYING:
        modal = _render_applying_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.RESULT_SUMMARY:
        modal = _render_result_summary_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)
    elif state.mode is TuiMode.HELP:
        modal = _render_help_modal(state, width, height, s)
        lines = _overlay_modal(lines, modal, width, height, s)

    return "\n".join(ansi_pad(line, width) for line in lines[:height])
