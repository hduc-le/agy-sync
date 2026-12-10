# Changelog

All notable changes to `agy-sync` are documented in this file.

## [Unreleased]

## [0.5.0] - 2026-12-10

### Added
- Portable bundle export (`agy-sync export --from {cli,desktop} [-s <uuid> | --all] -o <file.tar.gz | ->`) with WAL-safe SQLite backups, recursive subagent/brain/annotation bundling, `manifest.json` metadata + per-file SHA-256 checksums, atomic archive writing, and raw stdout streaming (`-o -`).
- Portable bundle import (`agy-sync import <file.tar.gz | -> --to {cli,desktop}`) with strict pre-extraction tar member security validation, full SHA-256 verification, deterministic cross-host UUID5 mapping (`antigravity-import:<host>:<store>:<cid>`) for idempotent re-imports, `--as-new` standalone cloning, repeatable `--map-workspace OLD_PREFIX=NEW_PREFIX` path rewriting, target Desktop project resolution, daemon safety guardrails, pre-write backups, and dry-run by default.
- Direct cross-machine SSH transfer (`agy-sync transfer --from <host>:<store> --to <host>:<store>`) streaming export directly into import across `local -> remote`, `remote -> local`, `remote -> remote`, and `local -> local` topologies with zero intermediate bundle files, safe SSH hostname validation and argument quoting, `--remote-bin`, and dry-run previews on the target host.
- Interactive TUI Remote Transfer mode (`[t]` Endpoint Picker reading SSH aliases from `~/.ssh/config`, plus `agy-sync tui --from <host>:<store> --to <host>:<store>`): fast `--manifest-only` session listing, `[L]` switch back to local mode, `[s]` Include subagents toggle (`--no-subagents` when off) in the Confirm Apply modal, and live `Applying Sync` progress feedback.

## [0.4.0] - 2026-12-08

### Added
- `--as-new` flag on `plan` and `sync` (plus `[c] Clone as new` toggle in the TUI Confirm Apply modal) to clone targeted session(s) as brand-new standalone sessions with fresh random UUIDv4s (root, subagents, and `trajectory_id`) without touching existing mirrors or `state.json` lineage records.
- Prefix matching support for `-s / --session` (e.g. `-s e40d7d34`).

## [0.3.1] - 2026-12-06

### Added
- Live `Applying Sync` progress bar modal (`TuiMode.APPLYING`) in the TUI after confirming apply, showing a spinner, percentage bar, session/node/bytes/OK/fail counters, current session & active stage, and scrolling completion log.
- Optional `on_progress` callback (`SyncProgress`) in `execute_sync_plan()` reporting node-level progress across root sessions and subagents.

## [0.3.0] - 2026-12-04

### Added
- Zero-dependency interactive Terminal UI (`agy-sync tui`, and automatic launch when running bare `agy-sync` in an interactive TTY) supporting macOS, Linux/SSH, and Windows.
- Clean 3-module TUI architecture (`tui_state.py`, `tui_render.py`, `tui.py`) with Unicode/Vietnamese/CJK display-width alignment, `NO_COLOR` support, adaptive split/stacked layouts (80x24 and wide terminals), and `SIGWINCH` live resizing.
- Interactive session browser with multi-select (`Space` / `a`), direction tabs (`1`/`2`/`3`), status filter cycling (`f`), live search (`/`), and detailed Inspector pane showing full title, UUIDs, subagent count, workspace URIs, target project, reason, and warnings.
- Centered modals for Desktop Project Picker (`p`), read-only Dry-Run Preview (`d` / `Enter`), Apply Confirmation (`x`) with safety toggles (`[l]` Live RPC auto-defaulted when Desktop daemon is running, `[w]` Allow Live CLI, `[F]` Force overwrite, `[b]` Pre-write backup), Sync Result Summary, and Help (`?`).
- Strict selected-action execution filtering so bidirectional selections apply only the exact `(direction, source_session_id)` sessions chosen by the user.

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
