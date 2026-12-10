"""Pure headless state machine, key reducer, and Unicode display-width utilities for the TUI."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum

from agy_sync.models import (
    ActionKind,
    Direction,
    ProjectInfo,
    StoreKind,
    StorePaths,
    SyncAction,
    SyncPlan,
    SyncProgress,
    SyncResult,
)
from agy_sync.transfer import TransferEndpoint

ActionKey = tuple[str, str]

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ZERO_WIDTH_CATEGORIES = frozenset({"Mn", "Me", "Cf"})


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI escape sequences from text."""
    return _ANSI_CSI_RE.sub("", text)


def char_width(ch: str) -> int:
    """Return terminal cell width (0, 1, or 2) for a single Unicode code point."""
    if not ch:
        return 0
    code = ord(ch)
    if code < 32 or 0x7F <= code <= 0x9F:
        return 0
    if unicodedata.category(ch) in _ZERO_WIDTH_CATEGORIES:
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Return rendered terminal cell width of plain text (combining marks = 0, CJK = 2)."""
    return sum(char_width(ch) for ch in text)


def visible_width(text: str) -> int:
    """Return rendered terminal cell width of text containing ANSI escape sequences."""
    return display_width(strip_ansi(text))


def sanitize_single_line(text: str) -> str:
    """Collapse newlines, tabs, and control characters into single spaces."""
    if not text:
        return ""
    cleaned_chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            cleaned_chars.append(" ")
        elif code < 32 or 0x7F <= code <= 0x9F:
            continue
        else:
            cleaned_chars.append(ch)
    return " ".join("".join(cleaned_chars).split())


def truncate_display(text: str, max_width: int, ellipsis: str = "...") -> str:
    """Truncate text to fit within max_width terminal cells without breaking combining marks."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text

    ell_w = display_width(ellipsis)
    if max_width <= ell_w:
        out_ell: list[str] = []
        used = 0
        for ch in ellipsis:
            cw = char_width(ch)
            if used + cw > max_width:
                break
            out_ell.append(ch)
            used += cw
        return "".join(out_ell)

    budget = max_width - ell_w
    out: list[str] = []
    used = 0
    for ch in text:
        cw = char_width(ch)
        if cw == 0:
            if out:
                out.append(ch)
            continue
        if used + cw > budget:
            break
        out.append(ch)
        used += cw

    prefix = "".join(out)
    trimmed = prefix.rstrip(" ")
    if trimmed:
        prefix = trimmed
    return f"{prefix}{ellipsis}"


def pad_display(text: str, width: int, align: str = "left") -> str:
    """Truncate and pad plain text to exact terminal cell width."""
    if width <= 0:
        return ""
    clamped = truncate_display(text, width)
    pad = max(0, width - display_width(clamped))
    if align == "right":
        return (" " * pad) + clamped
    if align == "center":
        left_pad = pad // 2
        right_pad = pad - left_pad
        return (" " * left_pad) + clamped + (" " * right_pad)
    return clamped + (" " * pad)


def wrap_display(text: str, width: int) -> list[str]:
    """Word-wrap text into lines whose display_width never exceeds width."""
    if width <= 0:
        return [""]
    if not text:
        return [""]

    lines: list[str] = []
    for raw_paragraph in text.splitlines() or [""]:
        words = raw_paragraph.split()
        if not words:
            lines.append("")
            continue
        current = ""
        current_w = 0
        for word in words:
            word_w = display_width(word)
            if current_w == 0:
                if word_w <= width:
                    current = word
                    current_w = word_w
                else:
                    lines.extend(_hard_wrap_token(word, width))
                    current = ""
                    current_w = 0
            elif current_w + 1 + word_w <= width:
                current = f"{current} {word}"
                current_w += 1 + word_w
            else:
                lines.append(current)
                if word_w <= width:
                    current = word
                    current_w = word_w
                else:
                    lines.extend(_hard_wrap_token(word, width))
                    current = ""
                    current_w = 0
        if current:
            lines.append(current)
    return lines or [""]


def _hard_wrap_token(token: str, width: int) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    used = 0
    for ch in token:
        cw = char_width(ch)
        if cw == 0:
            if buf:
                buf.append(ch)
            continue
        if used + cw > width and buf:
            parts.append("".join(buf))
            buf = [ch]
            used = cw
        else:
            buf.append(ch)
            used += cw
    if buf:
        parts.append("".join(buf))
    return parts or [""]


class TuiMode(str, Enum):
    """Active interaction mode of the TUI."""

    BROWSE = "browse"
    SEARCH = "search"
    PROJECT_PICKER = "project_picker"
    REMOTE_PICKER = "remote_picker"
    CONFIRM_APPLY = "confirm_apply"
    APPLYING = "applying"
    DRY_RUN_PREVIEW = "dry_run_preview"
    RESULT_SUMMARY = "result_summary"
    HELP = "help"


class FilterKind(str, Enum):
    """Session list filter mode."""

    ALL = "all"
    ACTIONABLE = "actionable"
    BACK_SYNC = "back_sync"
    UP_TO_DATE = "up_to_date"

    @property
    def label(self) -> str:
        labels = {
            FilterKind.ALL: "All",
            FilterKind.ACTIONABLE: "Actionable",
            FilterKind.BACK_SYNC: "Back-sync",
            FilterKind.UP_TO_DATE: "Synced",
        }
        return labels[self]

    def next_filter(self) -> FilterKind:
        order = (
            FilterKind.ALL,
            FilterKind.ACTIONABLE,
            FilterKind.BACK_SYNC,
            FilterKind.UP_TO_DATE,
        )
        idx = order.index(self)
        return order[(idx + 1) % len(order)]


@dataclass(frozen=True)
class ProjectChoice:
    """Single selectable entry in the Project Picker modal."""

    override_value: str | None
    label: str
    detail: str


def action_key(action: SyncAction) -> ActionKey:
    """Return the unique selection key for a SyncAction."""
    return (action.direction.value, action.source_session_id)


def build_project_choices(projects: Sequence[ProjectInfo]) -> list[ProjectChoice]:
    """Build ordered project choices for the Project Picker modal."""
    choices: list[ProjectChoice] = [
        ProjectChoice(
            override_value=None,
            label="(Auto-match by workspace)",
            detail="Match each CLI session workspace URI automatically",
        )
    ]

    regular = sorted(
        (p for p in projects if not p.is_sentinel),
        key=lambda p: (p.name.lower(), p.project_id),
    )
    for proj in regular:
        if proj.workspace_path is not None:
            detail = str(proj.workspace_path)
        elif proj.is_sidecar:
            detail = "(sidecar project)"
        else:
            detail = "(no workspace path)"
        choices.append(
            ProjectChoice(
                override_value=proj.project_id,
                label=proj.name,
                detail=detail,
            )
        )

    outside = next((p for p in projects if p.project_id == "outside-of-project"), None)
    choices.append(
        ProjectChoice(
            override_value="outside-of-project",
            label=outside.name if outside is not None else "Outside of Project",
            detail="Assign synced sessions outside any Desktop project",
        )
    )
    return choices


def find_matching_project_choice_index(
    choices: Sequence[ProjectChoice],
    override: str | None,
) -> int | None:
    """Return index of the ProjectChoice matching override (exact ID first, then name)."""
    if override is None:
        for idx, choice in enumerate(choices):
            if choice.override_value is None:
                return idx
        return None
    key = override.strip()
    for idx, choice in enumerate(choices):
        if choice.override_value == key:
            return idx
    key_lower = key.lower()
    for idx, choice in enumerate(choices):
        if choice.override_value is not None and choice.label.lower() == key_lower:
            return idx
    return None


def filter_plan_for_keys(plan: SyncPlan, keys: set[ActionKey]) -> SyncPlan:
    """Return a SyncPlan containing only actions matching the given (direction, source_id) keys."""
    filtered_actions = tuple(a for a in plan.actions if action_key(a) in keys)
    warnings: list[str] = []
    if plan.daemon_status.desktop_running and any(
        a.needs_write and a.target_store is StoreKind.DESKTOP for a in filtered_actions
    ):
        warnings.append(
            "Desktop daemon is running; direct writes will be blocked unless --live-rpc is used"
        )
    if plan.daemon_status.cli_running and any(
        a.needs_write and a.target_store is StoreKind.CLI for a in filtered_actions
    ):
        warnings.append(
            "CLI daemon is running; direct writes will be blocked unless --allow-live is used"
        )
    return SyncPlan(
        direction=plan.direction,
        paths=plan.paths,
        daemon_status=plan.daemon_status,
        actions=filtered_actions,
        warnings=tuple(warnings),
    )


def _default_live_rpc(plan: SyncPlan, targets: Sequence[SyncAction]) -> bool:
    if not plan.daemon_status.desktop_running:
        return False
    return any(a.target_store is StoreKind.DESKTOP for a in targets)


@dataclass
class TuiState:
    """Mutable headless state for the interactive agy-sync TUI."""

    paths: StorePaths
    projects: tuple[ProjectInfo, ...]
    plan: SyncPlan
    direction: Direction = Direction.BIDIRECTIONAL
    filter_kind: FilterKind = FilterKind.ALL
    search_query: str = ""
    cursor: int = 0
    scroll_offset: int = 0
    selected_keys: set[ActionKey] = field(default_factory=set)
    project_override: str | None = None
    opt_live_rpc: bool = False
    opt_allow_live: bool = False
    opt_force: bool = False
    opt_as_new: bool = False
    opt_include_subagents: bool = True
    opt_backup: bool = True
    remote_source: TransferEndpoint | None = None
    remote_target: TransferEndpoint | None = None
    ssh_hosts: tuple[str, ...] = ()
    picker_src_host_idx: int = 0
    picker_src_store: StoreKind = StoreKind.CLI
    picker_dst_host_idx: int = 0
    picker_dst_store: StoreKind = StoreKind.DESKTOP
    picker_focus_row: int = 0
    mode: TuiMode = TuiMode.BROWSE
    modal_cursor: int = 0
    modal_scroll: int = 0
    status_banner: str = ""
    last_result: SyncResult | None = None
    apply_progress: SyncProgress | None = None
    progress_tick: int = 0
    list_viewport_height: int = 12

    def __post_init__(self) -> None:
        if not self.opt_live_rpc and self.plan.daemon_status.desktop_running:
            desktop_writable = [
                a
                for a in self.plan.actions
                if a.target_store is StoreKind.DESKTOP and a.needs_write
            ]
            if desktop_writable:
                self.opt_live_rpc = True

    @property
    def is_remote_mode(self) -> bool:
        return self.remote_source is not None and self.remote_target is not None

    def picker_host_options(self) -> list[str]:
        """Return ordered selectable hosts for the Remote Picker ('local' + SSH config hosts)."""
        hosts = ["local"]
        seen = {"local"}
        for h in self.ssh_hosts:
            if h not in seen:
                seen.add(h)
                hosts.append(h)
        for ep in (self.remote_source, self.remote_target):
            if ep is not None and ep.host not in seen:
                seen.add(ep.host)
                hosts.append(ep.host)
        return hosts

    def remote_route_label(self) -> str:
        if self.remote_source is None or self.remote_target is None:
            return ""
        return f"{self.remote_source.label} → {self.remote_target.label}"

    def visible_actions(self) -> list[SyncAction]:
        """Return plan actions filtered by filter_kind and search_query."""
        items: list[SyncAction] = []
        query = self.search_query.strip().lower()
        for action in self.plan.actions:
            if not _matches_filter(action, self.filter_kind):
                continue
            if query and not _matches_query(action, query):
                continue
            items.append(action)
        return items

    def current_action(self) -> SyncAction | None:
        """Return the currently highlighted SyncAction, or None if the list is empty."""
        visible = self.visible_actions()
        if 0 <= self.cursor < len(visible):
            return visible[self.cursor]
        return None

    def target_actions(self) -> list[SyncAction]:
        """Return selected actions, or the highlighted action when nothing is selected."""
        if self.selected_keys:
            return [a for a in self.plan.actions if action_key(a) in self.selected_keys]
        current = self.current_action()
        return [current] if current is not None else []

    def effective_writable_actions(
        self,
        actions: Sequence[SyncAction] | None = None,
    ) -> list[SyncAction]:
        """Return actions that will write under the current opt_force / opt_as_new setting."""
        pool = self.target_actions() if actions is None else list(actions)
        if self.opt_as_new:
            return [a for a in pool if a.id_map]
        if self.opt_force:
            return [
                a
                for a in pool
                if a.needs_write or a.kind in (ActionKind.CONFLICT, ActionKind.UP_TO_DATE)
            ]
        return [a for a in pool if a.needs_write]

    def project_override_label(self) -> str:
        """Human-readable label for the active project override, or empty string if auto."""
        if self.project_override is None:
            return ""
        choices = build_project_choices(self.projects)
        match_idx = find_matching_project_choice_index(choices, self.project_override)
        if match_idx is not None:
            return choices[match_idx].label
        return self.project_override

    def clamp_cursor(self, viewport_height: int | None = None) -> None:
        """Clamp cursor and scroll_offset to valid visible list bounds."""
        if viewport_height is not None and viewport_height > 0:
            self.list_viewport_height = viewport_height
        visible = self.visible_actions()
        if not visible:
            self.cursor = 0
            self.scroll_offset = 0
            return
        self.cursor = max(0, min(self.cursor, len(visible) - 1))
        vh = max(1, self.list_viewport_height)
        if self.cursor < self.scroll_offset:
            self.scroll_offset = self.cursor
        elif self.cursor >= self.scroll_offset + vh:
            self.scroll_offset = self.cursor - vh + 1
        max_scroll = max(0, len(visible) - vh)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))

    def apply_new_plan(
        self,
        plan: SyncPlan,
        *,
        projects: Sequence[ProjectInfo] | None = None,
    ) -> None:
        """Update plan (and optionally projects), pruning stale selections and clamping cursor."""
        self.plan = plan
        if projects is not None:
            self.projects = tuple(projects)
        valid_keys = {action_key(a) for a in plan.actions}
        self.selected_keys.intersection_update(valid_keys)
        self.clamp_cursor()


def _matches_filter(action: SyncAction, filter_kind: FilterKind) -> bool:
    if filter_kind is FilterKind.ALL:
        return True
    if filter_kind is FilterKind.ACTIONABLE:
        return action.kind in (ActionKind.CREATE, ActionKind.UPDATE, ActionKind.CONFLICT)
    if filter_kind is FilterKind.BACK_SYNC:
        return action.is_back_sync
    if filter_kind is FilterKind.UP_TO_DATE:
        return action.kind is ActionKind.UP_TO_DATE
    return True


def _matches_query(action: SyncAction, query_lower: str) -> bool:
    haystack = " ".join(
        (
            action.title,
            action.source_session_id,
            action.target_session_id,
            action.target_project_name,
            action.target_project_id,
            action.reason,
            " ".join(action.source_tree.root.workspace_uris),
        )
    ).lower()
    return query_lower in haystack


def normalize_key(key: str) -> str:
    """Normalize raw single-char control aliases to canonical key names."""
    if key == " ":
        return "SPACE"
    if key in ("\r", "\n"):
        return "ENTER"
    if key == "\x1b":
        return "ESC"
    if key in ("\x7f", "\x08"):
        return "BACKSPACE"
    if key == "\t":
        return "TAB"
    if key == "\x03":
        return "CTRL_C"
    if key == "\x0c":
        return "CTRL_L"
    if key == "\x15":
        return "CTRL_U"
    return key


def handle_key(state: TuiState, key: str) -> str | None:
    """Pure state reducer returning a command ('quit', 'refresh', 'replan',
    'execute_apply', 'execute_dry_run') or None.
    """
    k = normalize_key(key)
    if not k:
        return None
    if k == "CTRL_C":
        return "quit"

    if state.mode is TuiMode.BROWSE:
        return _handle_browse(state, k)
    if state.mode is TuiMode.SEARCH:
        return _handle_search(state, k)
    if state.mode is TuiMode.PROJECT_PICKER:
        return _handle_project_picker(state, k)
    if state.mode is TuiMode.REMOTE_PICKER:
        return _handle_remote_picker(state, k)
    if state.mode is TuiMode.DRY_RUN_PREVIEW:
        return _handle_dry_run_preview(state, k)
    if state.mode is TuiMode.CONFIRM_APPLY:
        return _handle_confirm_apply(state, k)
    if state.mode is TuiMode.APPLYING:
        return None
    if state.mode is TuiMode.RESULT_SUMMARY:
        return _handle_result_summary(state, k)
    if state.mode is TuiMode.HELP:
        return _handle_help(state, k)
    return None


def _open_confirm_apply(state: TuiState) -> None:
    targets = state.target_actions()
    if not targets:
        state.status_banner = "No sessions to apply"
        return
    state.opt_live_rpc = _default_live_rpc(state.plan, targets)
    state.opt_as_new = False
    state.mode = TuiMode.CONFIRM_APPLY
    state.modal_scroll = 0
    state.status_banner = ""


def _handle_browse(state: TuiState, k: str) -> str | None:
    if k == "q":
        return "quit"

    visible = state.visible_actions()
    if k in ("UP", "k"):
        state.cursor -= 1
        state.clamp_cursor()
        state.status_banner = ""
        return None
    if k in ("DOWN", "j"):
        state.cursor += 1
        state.clamp_cursor()
        state.status_banner = ""
        return None
    if k in ("HOME", "g"):
        state.cursor = 0
        state.clamp_cursor()
        state.status_banner = ""
        return None
    if k in ("END", "G"):
        state.cursor = max(0, len(visible) - 1)
        state.clamp_cursor()
        state.status_banner = ""
        return None
    if k == "PAGE_UP":
        step = max(1, state.list_viewport_height - 1)
        state.cursor -= step
        state.clamp_cursor()
        state.status_banner = ""
        return None
    if k == "PAGE_DOWN":
        step = max(1, state.list_viewport_height - 1)
        state.cursor += step
        state.clamp_cursor()
        state.status_banner = ""
        return None

    if k == "SPACE":
        current = state.current_action()
        if current is not None:
            key = action_key(current)
            if key in state.selected_keys:
                state.selected_keys.remove(key)
            else:
                state.selected_keys.add(key)
            count = len(state.selected_keys)
            state.status_banner = f"{count} session(s) selected" if count else "Selection cleared"
        return None

    if k == "a":
        if not visible:
            state.status_banner = "No visible sessions to select"
            return None
        actionable_keys = [
            action_key(a)
            for a in visible
            if a.needs_write or a.kind is ActionKind.CONFLICT
        ]
        target_pool = actionable_keys if actionable_keys else [action_key(a) for a in visible]
        if all(ak in state.selected_keys for ak in target_pool):
            for a in visible:
                state.selected_keys.discard(action_key(a))
            state.status_banner = "Cleared visible selection"
        else:
            state.selected_keys.update(target_pool)
            kind_desc = "actionable" if actionable_keys else "visible"
            state.status_banner = f"Selected {len(target_pool)} {kind_desc} session(s)"
        return None

    if k == "c":
        if state.selected_keys:
            state.selected_keys.clear()
            state.status_banner = "Selection cleared"
        return None

    if k == "ESC":
        if state.search_query:
            state.search_query = ""
            state.cursor = 0
            state.scroll_offset = 0
            state.clamp_cursor()
            state.status_banner = "Search cleared"
        elif state.selected_keys:
            state.selected_keys.clear()
            state.status_banner = "Selection cleared"
        return None

    if k == "1":
        if state.is_remote_mode:
            state.status_banner = "In remote transfer mode — press [t] to switch endpoints or local"
            return None
        if state.direction is not Direction.BIDIRECTIONAL:
            state.direction = Direction.BIDIRECTIONAL
            state.cursor = 0
            state.scroll_offset = 0
            state.status_banner = "Direction: Both (CLI <-> Desktop)"
            return "replan"
        return None
    if k == "2":
        if state.is_remote_mode:
            state.status_banner = "In remote transfer mode — press [t] to switch endpoints or local"
            return None
        if state.direction is not Direction.CLI_TO_DESKTOP:
            state.direction = Direction.CLI_TO_DESKTOP
            state.cursor = 0
            state.scroll_offset = 0
            state.status_banner = "Direction: CLI -> Desktop"
            return "replan"
        return None
    if k == "3":
        if state.is_remote_mode:
            state.status_banner = "In remote transfer mode — press [t] to switch endpoints or local"
            return None
        if state.direction is not Direction.DESKTOP_TO_CLI:
            state.direction = Direction.DESKTOP_TO_CLI
            state.cursor = 0
            state.scroll_offset = 0
            state.status_banner = "Direction: Desktop -> CLI"
            return "replan"
        return None

    if k == "t":
        _open_remote_picker(state)
        return None

    if k in ("f", "TAB"):
        state.filter_kind = state.filter_kind.next_filter()
        state.cursor = 0
        state.scroll_offset = 0
        state.clamp_cursor()
        state.status_banner = f"Filter: {state.filter_kind.label}"
        return None

    if k == "/":
        state.mode = TuiMode.SEARCH
        state.status_banner = ""
        return None

    if k == "p":
        choices = build_project_choices(state.projects)
        match_idx = find_matching_project_choice_index(choices, state.project_override)
        state.modal_cursor = match_idx if match_idx is not None else 0
        state.modal_scroll = 0
        state.mode = TuiMode.PROJECT_PICKER
        state.status_banner = ""
        return None

    if k in ("d", "ENTER"):
        if not state.target_actions():
            state.status_banner = "No sessions to preview"
            return None
        state.mode = TuiMode.DRY_RUN_PREVIEW
        state.modal_scroll = 0
        state.status_banner = ""
        return "execute_dry_run"

    if k == "x":
        _open_confirm_apply(state)
        return None

    if k in ("r", "CTRL_L"):
        state.status_banner = "Refreshed sync plan"
        return "refresh"

    if k in ("?", "h"):
        state.mode = TuiMode.HELP
        state.modal_scroll = 0
        return None

    return None


def _handle_search(state: TuiState, k: str) -> str | None:
    if k == "ENTER":
        state.mode = TuiMode.BROWSE
        state.clamp_cursor()
        return None
    if k == "ESC":
        state.search_query = ""
        state.cursor = 0
        state.scroll_offset = 0
        state.mode = TuiMode.BROWSE
        state.clamp_cursor()
        state.status_banner = "Search cleared"
        return None
    if k == "BACKSPACE":
        if state.search_query:
            state.search_query = state.search_query[:-1]
            state.cursor = 0
            state.scroll_offset = 0
            state.clamp_cursor()
        return None
    if k == "CTRL_U":
        state.search_query = ""
        state.cursor = 0
        state.scroll_offset = 0
        state.clamp_cursor()
        return None
    if k == "UP":
        state.cursor -= 1
        state.clamp_cursor()
        return None
    if k == "DOWN":
        state.cursor += 1
        state.clamp_cursor()
        return None
    if k == "SPACE":
        state.search_query += " "
        state.cursor = 0
        state.scroll_offset = 0
        state.clamp_cursor()
        return None
    if len(k) == 1 and k.isprintable():
        state.search_query += k
        state.cursor = 0
        state.scroll_offset = 0
        state.clamp_cursor()
        return None
    return None


def _handle_project_picker(state: TuiState, k: str) -> str | None:
    choices = build_project_choices(state.projects)
    if k in ("ESC", "q", "p"):
        state.mode = TuiMode.BROWSE
        return None
    if k in ("UP", "k"):
        state.modal_cursor = max(0, state.modal_cursor - 1)
        return None
    if k in ("DOWN", "j"):
        state.modal_cursor = min(max(0, len(choices) - 1), state.modal_cursor + 1)
        return None
    if k in ("HOME", "g"):
        state.modal_cursor = 0
        return None
    if k in ("END", "G"):
        state.modal_cursor = max(0, len(choices) - 1)
        return None
    if k in ("ENTER", "SPACE"):
        idx = max(0, min(state.modal_cursor, len(choices) - 1))
        chosen = choices[idx]
        state.project_override = chosen.override_value
        state.mode = TuiMode.BROWSE
        state.status_banner = f"Target project: {chosen.label}"
        return "replan"
    return None


def _open_remote_picker(state: TuiState) -> None:
    hosts = state.picker_host_options()
    if state.remote_source is not None:
        state.picker_src_host_idx = (
            hosts.index(state.remote_source.host) if state.remote_source.host in hosts else 0
        )
        state.picker_src_store = state.remote_source.store
    else:
        state.picker_src_host_idx = 1 if len(hosts) > 1 else 0
        state.picker_src_store = StoreKind.DESKTOP
    if state.remote_target is not None:
        state.picker_dst_host_idx = (
            hosts.index(state.remote_target.host) if state.remote_target.host in hosts else 0
        )
        state.picker_dst_store = state.remote_target.store
    else:
        state.picker_dst_host_idx = 0
        state.picker_dst_store = StoreKind.DESKTOP
    state.picker_focus_row = 0
    state.mode = TuiMode.REMOTE_PICKER
    state.status_banner = ""


def _handle_remote_picker(state: TuiState, k: str) -> str | None:
    hosts = state.picker_host_options()
    if k in ("ESC", "q", "t"):
        state.mode = TuiMode.BROWSE
        return None
    if k == "L":
        state.remote_source = None
        state.remote_target = None
        state.selected_keys.clear()
        state.cursor = 0
        state.scroll_offset = 0
        state.mode = TuiMode.BROWSE
        state.status_banner = "Switched back to local sync mode"
        return "replan"
    if k in ("UP", "k"):
        state.picker_focus_row = (state.picker_focus_row - 1) % 4
        return None
    if k in ("DOWN", "j", "TAB"):
        state.picker_focus_row = (state.picker_focus_row + 1) % 4
        return None
    if k in ("LEFT", "h", "RIGHT", "l", "SPACE"):
        step = -1 if k in ("LEFT", "h") else 1
        if state.picker_focus_row == 0:
            state.picker_src_host_idx = (state.picker_src_host_idx + step) % len(hosts)
        elif state.picker_focus_row == 1:
            state.picker_src_store = state.picker_src_store.other
        elif state.picker_focus_row == 2:
            state.picker_dst_host_idx = (state.picker_dst_host_idx + step) % len(hosts)
        elif state.picker_focus_row == 3:
            state.picker_dst_store = state.picker_dst_store.other
        return None
    if k == "ENTER":
        src_host = hosts[state.picker_src_host_idx % len(hosts)]
        dst_host = hosts[state.picker_dst_host_idx % len(hosts)]
        state.remote_source = TransferEndpoint(host=src_host, store=state.picker_src_store)
        state.remote_target = TransferEndpoint(host=dst_host, store=state.picker_dst_store)
        state.selected_keys.clear()
        state.cursor = 0
        state.scroll_offset = 0
        state.mode = TuiMode.BROWSE
        state.status_banner = f"Remote route: {state.remote_route_label()}"
        return "connect_remote"
    return None


def _handle_dry_run_preview(state: TuiState, k: str) -> str | None:
    if k in ("ESC", "ENTER", "q", "d"):
        state.mode = TuiMode.BROWSE
        state.modal_scroll = 0
        return None
    if k == "x":
        _open_confirm_apply(state)
        return None
    if k in ("UP", "k"):
        state.modal_scroll = max(0, state.modal_scroll - 1)
        return None
    if k in ("DOWN", "j"):
        state.modal_scroll += 1
        return None
    if k == "PAGE_UP":
        state.modal_scroll = max(0, state.modal_scroll - 6)
        return None
    if k == "PAGE_DOWN":
        state.modal_scroll += 6
        return None
    return None


def _handle_confirm_apply(state: TuiState, k: str) -> str | None:
    if k in ("ESC", "n", "q"):
        state.mode = TuiMode.BROWSE
        state.modal_scroll = 0
        state.status_banner = "Apply cancelled"
        return None
    if k == "l":
        state.opt_live_rpc = not state.opt_live_rpc
        return None
    if k == "w":
        state.opt_allow_live = not state.opt_allow_live
        return None
    if k == "F":
        state.opt_force = not state.opt_force
        return None
    if k == "c":
        state.opt_as_new = not state.opt_as_new
        return None
    if k == "s" and state.is_remote_mode:
        state.opt_include_subagents = not state.opt_include_subagents
        return None
    if k == "b":
        state.opt_backup = not state.opt_backup
        return None
    if k in ("UP", "k"):
        state.modal_scroll = max(0, state.modal_scroll - 1)
        return None
    if k in ("DOWN", "j"):
        state.modal_scroll += 1
        return None
    if k in ("y", "ENTER"):
        return "execute_apply"
    return None


def _handle_result_summary(state: TuiState, k: str) -> str | None:
    if k in ("ENTER", "ESC", "q", "SPACE"):
        state.mode = TuiMode.BROWSE
        state.modal_scroll = 0
        return "refresh"
    if k in ("UP", "k"):
        state.modal_scroll = max(0, state.modal_scroll - 1)
        return None
    if k in ("DOWN", "j"):
        state.modal_scroll += 1
        return None
    if k == "PAGE_UP":
        state.modal_scroll = max(0, state.modal_scroll - 6)
        return None
    if k == "PAGE_DOWN":
        state.modal_scroll += 6
        return None
    return None


def _handle_help(state: TuiState, k: str) -> str | None:
    if k in ("ESC", "?", "q", "ENTER", "SPACE", "h"):
        state.mode = TuiMode.BROWSE
        state.modal_scroll = 0
        return None
    if k in ("UP", "k"):
        state.modal_scroll = max(0, state.modal_scroll - 1)
        return None
    if k in ("DOWN", "j"):
        state.modal_scroll += 1
        return None
    return None
