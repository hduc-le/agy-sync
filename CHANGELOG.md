# Changelog

All notable changes to `agy-sync` are documented in this file.

## [0.2.0] - 2026-12-04

### Added
- Symmetric fast-forward back-sync (`mirror -> origin`) so users can ping-pong on the same conversation across CLI and Desktop (`CLI A -> Desktop A' -> chat on Desktop -> back-sync A' -> A -> chat on CLI -> sync A -> A' -> ...`) without creating duplicate UUID loops or overwriting diverged edits.
- Unified tree ID resolution (`resolve_tree_id_map`) that maps known mirror nodes back to their exact target-store UUIDs while deterministically mapping newly spawned subagents and recording their lineage in `state.json`.
- Strict ledger watermark safety checks on back-sync (fast-forward only when mirror changed and origin is proven untouched; `CONFLICT` when both sides diverged or when no ledger watermark exists, overridable with `--force`).
- Preservation of existing Desktop `project_id` and `folder_uri` when back-syncing a CLI mirror into a Desktop origin (unless `--project` is explicitly specified).
- Collision-free `Direction.BIDIRECTIONAL` (`--direction both`) coordination so `cli-to-desktop` and `desktop-to-cli` never collide on the same conversation pair in a single run.
- Per-conversation `.db` pre-write backups (`<backup_root>/<timestamp>/<store>/conversations/<dst_cid>.db`) via `sqlite3.Connection.backup()` whenever an existing target conversation database is updated.
- `is_back_sync` flag on `SyncAction`, surfaced in both `--json` output and human-readable `plan`/`sync` output (`[back-sync]`).

## [0.1.0] - 2026-12-04

### Added
- Bidirectional conversation sync engine (`cli-to-desktop`, `desktop-to-cli`, `both`) with `--dry-run` as the default mode.
- Pure-Python protobuf wire parser/serializer with recursive length-prefixed rewriting for variable-length brain paths and 36-byte UUIDs.
- WAL-safe SQLite copying via `sqlite3.Connection.backup()` with `PRAGMA integrity_check` verification and atomic file replacement.
- Recursive multi-level subagent tree discovery and sync (`conversation_summaries`, `conversation_parents`, `conversations_fts`, `brain/`, `annotations/*.pbtxt`, and proto summary caches).
- Two-layer anti-loop idempotency combining deterministic UUID5 mapping, persistent lineage ledger (`~/.gemini/agy-sync/state.json`), and stateless reverse-map detection.
- Project discovery supporting both `gitFolder.folderUri` and direct `folderUri` schemas with strict segment-boundary longest-prefix matching.
- Live daemon detection (`daemon/hub_*.json`) with write guardrails, `--live-rpc` Desktop registration, and automatic pre-write backups.
- CLI (`agy-sync status`, `projects`, `plan`, `sync`) with `--json` output and full isolated pytest suite.
