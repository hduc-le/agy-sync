"""Typed data models for agy-sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class StoreKind(str, Enum):
    """Supported Antigravity storage locations."""

    CLI = "cli"
    DESKTOP = "desktop"

    @property
    def other(self) -> StoreKind:
        return StoreKind.DESKTOP if self is StoreKind.CLI else StoreKind.CLI

    @property
    def app_data_dir(self) -> str:
        return "antigravity-cli" if self is StoreKind.CLI else "antigravity"

    @property
    def proto_cache_name(self) -> str:
        if self is StoreKind.CLI:
            return "jetbox_summaries_proto.pb"
        return "agyhub_summaries_proto.pb"

    @property
    def trajectory_source_int(self) -> int:
        return 17 if self is StoreKind.CLI else 1


class Direction(str, Enum):
    """Sync direction between CLI and Desktop stores."""

    CLI_TO_DESKTOP = "cli-to-desktop"
    DESKTOP_TO_CLI = "desktop-to-cli"
    BIDIRECTIONAL = "both"

    @property
    def source_store(self) -> StoreKind:
        if self is Direction.CLI_TO_DESKTOP:
            return StoreKind.CLI
        if self is Direction.DESKTOP_TO_CLI:
            return StoreKind.DESKTOP
        raise ValueError("BIDIRECTIONAL has no single source store")

    @property
    def target_store(self) -> StoreKind:
        if self is Direction.CLI_TO_DESKTOP:
            return StoreKind.DESKTOP
        if self is Direction.DESKTOP_TO_CLI:
            return StoreKind.CLI
        raise ValueError("BIDIRECTIONAL has no single target store")

    @property
    def reversed(self) -> Direction:
        if self is Direction.CLI_TO_DESKTOP:
            return Direction.DESKTOP_TO_CLI
        if self is Direction.DESKTOP_TO_CLI:
            return Direction.CLI_TO_DESKTOP
        raise ValueError("BIDIRECTIONAL cannot be reversed")


class ActionKind(str, Enum):
    """Planned action for a root conversation tree."""

    CREATE = "create"
    UPDATE = "update"
    UP_TO_DATE = "up-to-date"
    CONFLICT = "conflict"
    SKIP = "skip"


@dataclass(frozen=True)
class StorePaths:
    """Resolved root directories for CLI, Desktop, shared config, and sync state."""

    cli_dir: Path
    app_dir: Path
    config_dir: Path
    state_file: Path | None = None
    backup_dir: Path | None = None

    @classmethod
    def default(cls) -> StorePaths:
        home = Path.home() / ".gemini"
        return cls(
            cli_dir=home / "antigravity-cli",
            app_dir=home / "antigravity",
            config_dir=home / "config",
            state_file=home / "agy-sync" / "state.json",
            backup_dir=home / "agy-sync" / "backups",
        )

    def dir_for(self, store: StoreKind) -> Path:
        return self.cli_dir if store is StoreKind.CLI else self.app_dir

    def resolved_state_file(self) -> Path:
        if self.state_file is not None:
            return self.state_file
        return self.app_dir.parent / "agy-sync" / "state.json"

    def resolved_backup_dir(self) -> Path:
        if self.backup_dir is not None:
            return self.backup_dir
        return self.resolved_state_file().parent / "backups"


@dataclass(frozen=True)
class ProjectInfo:
    """Discovered project definition from ~/.gemini/config/projects/*.json."""

    project_id: str
    name: str
    folder_uri: str
    workspace_path: Path | None
    folder_uris: tuple[str, ...] = ()
    workspace_paths: tuple[Path, ...] = ()
    is_sentinel: bool = False
    is_sidecar: bool = False
    raw_source: str = ""


@dataclass(frozen=True)
class SessionSummary:
    """Normalized conversation metadata from a store's summary DB and session DB."""

    session_id: str
    store: StoreKind
    title: str
    project_id: str
    workspace_uris: tuple[str, ...]
    source: int
    step_count: int
    last_modified_ms: int
    created_ms: int
    app_data_dir: str
    parent_conversation_id: str | None = None
    raw_summary: bytes | None = None
    db_path: Path | None = None
    db_mtime_ns: int = 0
    is_subagent: bool = False
    preview: str = ""
    last_modified_time: str = ""
    last_user_input_time: str = ""
    last_user_input_step_index: int = -1
    status: str = ""
    agent_name: str = ""
    nesting_depth: int = 0
    battle_id: str = ""
    winning_conversation_id: str = ""
    not_fully_idle: bool = False
    killed: bool = False
    group_id: str = ""
    summary_source_str: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionTree:
    """A root conversation together with all recursively discovered subagent descendants."""

    root: SessionSummary
    descendants: tuple[SessionSummary, ...] = ()
    parent_edges: tuple[tuple[str, str], ...] = ()

    def all_sessions(self) -> tuple[SessionSummary, ...]:
        return (self.root, *self.descendants)

    def session_ids(self) -> tuple[str, ...]:
        return tuple(s.session_id for s in self.all_sessions())


@dataclass(frozen=True)
class DaemonInfo:
    """Information about a single Antigravity daemon lock/hub file."""

    store: StoreKind
    hub_file: Path
    pid: int | None
    alive: bool
    port: int | None = None
    https_port: int | None = None
    csrf_token: str = ""
    ls_version: str = ""
    process_name: str = ""


@dataclass(frozen=True)
class DaemonStatus:
    """Running daemon state across CLI and Desktop stores."""

    cli_daemons: tuple[DaemonInfo, ...] = ()
    desktop_daemons: tuple[DaemonInfo, ...] = ()

    @property
    def cli_running(self) -> bool:
        return any(d.alive for d in self.cli_daemons)

    @property
    def desktop_running(self) -> bool:
        return any(d.alive for d in self.desktop_daemons)

    def is_running(self, store: StoreKind) -> bool:
        return self.cli_running if store is StoreKind.CLI else self.desktop_running

    def active_daemons(self, store: StoreKind) -> tuple[DaemonInfo, ...]:
        daemons = self.cli_daemons if store is StoreKind.CLI else self.desktop_daemons
        return tuple(d for d in daemons if d.alive)


@dataclass(frozen=True)
class SyncAction:
    """A single planned sync operation for a root conversation tree."""

    kind: ActionKind
    direction: Direction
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
    is_back_sync: bool = False
    is_clone: bool = False

    @property
    def needs_write(self) -> bool:
        return self.kind in (ActionKind.CREATE, ActionKind.UPDATE)


@dataclass(frozen=True)
class SyncPlan:
    """Complete read-only sync plan produced before any filesystem mutation."""

    direction: Direction
    paths: StorePaths
    daemon_status: DaemonStatus
    actions: tuple[SyncAction, ...] = ()
    warnings: tuple[str, ...] = ()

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
class SyncProgress:
    """Real-time progress snapshot emitted while execute_sync_plan runs."""

    completed_actions: int
    total_actions: int
    completed_nodes: int
    total_nodes: int
    current_action: SyncAction | None = None
    stage: str = ""
    bytes_written: int = 0
    succeeded_count: int = 0
    failed_count: int = 0
    recent_items: tuple[tuple[bool, str], ...] = ()

    @property
    def percent(self) -> int:
        if self.total_nodes > 0:
            ratio = self.completed_nodes / self.total_nodes
        elif self.total_actions > 0:
            ratio = self.completed_actions / self.total_actions
        else:
            return 100
        return max(0, min(100, int(round(ratio * 100))))


@dataclass(frozen=True)
class ActionOutcome:
    """Execution outcome for a single planned sync action."""

    action: SyncAction
    applied: bool
    success: bool
    error: str | None = None
    bytes_written: int = 0


@dataclass(frozen=True)
class SyncResult:
    """Aggregate result of executing (or dry-running) a SyncPlan."""

    plan: SyncPlan
    dry_run: bool
    outcomes: tuple[ActionOutcome, ...] = ()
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
