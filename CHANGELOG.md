# Changelog

All notable changes to `agy-sync` are documented in this file.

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
