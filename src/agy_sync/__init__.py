"""Bidirectional conversation sync between Antigravity CLI and Antigravity Desktop."""

from agy_sync.bundle import (
    BundleError,
    ExportResult,
    ImportAction,
    ImportOutcome,
    ImportPlan,
    ImportResult,
    export_sessions,
    import_bundle,
    import_cid,
    parse_workspace_mapping,
)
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
from agy_sync.transfer import (
    TransferEndpoint,
    TransferError,
    TransferResult,
    parse_endpoint,
    transfer_sessions,
)

__all__ = [
    "ActionKind",
    "ActionOutcome",
    "BundleError",
    "DaemonInfo",
    "DaemonStatus",
    "Direction",
    "ExportResult",
    "ImportAction",
    "ImportOutcome",
    "ImportPlan",
    "ImportResult",
    "ProjectInfo",
    "SessionSummary",
    "SessionTree",
    "StoreKind",
    "StorePaths",
    "SyncAction",
    "SyncPlan",
    "SyncResult",
    "TransferEndpoint",
    "TransferError",
    "TransferResult",
    "__version__",
    "build_sync_plan",
    "execute_sync_plan",
    "export_sessions",
    "import_bundle",
    "import_cid",
    "parse_endpoint",
    "parse_workspace_mapping",
    "transfer_sessions",
]

__version__ = "0.5.0"
