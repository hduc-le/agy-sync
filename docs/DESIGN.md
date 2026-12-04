# `agy-sync` Technical Design Specification

Bidirectional, non-destructive conversation synchronization tool between **Antigravity CLI** (`~/.gemini/antigravity-cli`) and **Antigravity Desktop** (`~/.gemini/antigravity`).

## 1. Goals & Core Invariants

1. **Bidirectional fidelity**: Sync conversations `cli -> desktop`, `desktop -> cli`, or `both` while preserving full step history, subagent trees of arbitrary nesting depth, brain artifacts, titles, annotations, timestamps, and workspace metadata.
2. **Non-destructive by construction**: Source stores are opened strictly read-only (`file:<path>?mode=ro`). The tool never deletes, prunes, or mutates source conversations or source summary rows.
3. **Zero corruption & zero daemon races**:
   - SQLite databases are copied via `sqlite3.Connection.backup()` (WAL-safe), never `shutil.copy2()`.
   - Protobuf blobs are rewritten using a wire-format-aware length-prefixed rewriter, never naive `bytes.replace()` on variable-length strings.
   - Active Desktop or CLI daemons are detected before writing; direct SQLite/proto writes against a live target daemon are blocked unless routed through safe live RPCs.
4. **Anti-loop idempotency & fast-forward back-sync**: Syncing `A -> A'` and continuing on `A'` never creates duplicate ping-pong UUID loops (`A''`). Instead, `agy-sync` supports symmetric fast-forward back-sync (`A' -> A`) whenever the mirror changed and the ledger proves the origin is untouched, while flagging `CONFLICT` on divergence or missing watermarks.
5. **Strict `--dry-run` mode**: Performs complete discovery, project matching, tree resolution, anti-loop classification, and diff reporting with zero filesystem writes.
6. **Zero runtime third-party dependencies**: Pure Python 3.10+ standard library (`sqlite3`, `uuid`, `json`, `urllib`, `argparse`, `dataclasses`, `pathlib`, `tempfile`).

### Known Bugs in `agy-session-migrator` Addressed Here

| `agy-session-migrator` Limitation / Bug | `agy-sync` Fix |
| :--- | :--- |
| One-way only (`CLI -> Desktop`) | Full bidirectional (`cli-to-desktop`, `desktop-to-cli`, `both`) with direction-specific field transforms |
| `discover_projects` only checks `resources[0]['gitFolder']['folderUri']` | Supports `gitFolder.folderUri`, direct `folderUri`, multi-resource projects, and sidecar-only projects |
| `shutil.copy2()` on SQLite `.db` files misses uncommitted `-wal` frames | WAL-safe `sqlite3.Connection.backup()` into a staged temp file + `PRAGMA integrity_check` + atomic `os.replace()` |
| Direct writes to `conversation_summaries.db` and `agyhub_summaries_proto.pb` while Desktop daemon is running | Guarded daemon detection: offline atomic writes when stopped; live RPC-only registration when `--live-rpc` is used on running Desktop |
| Subagent discovery only checks 1 level (`parent_conversation_id`) and skips `conversation_parents` table and subagent summaries | Full recursive BFS/DFS tree discovery across `conversation_summaries`, `conversation_parents`, and `trajectory_metadata_blob`; syncs all descendants' summaries and parent edges |
| Naive `bytes.replace()` only handles 36-byte UUIDs; leaves `antigravity-cli/brain/<cid>` paths broken (changing length by 4 bytes would corrupt protobuf wire format) | Wire-format-aware recursive protobuf rewriter that updates both UUIDs and brain directory paths while recomputing varint length prefixes |
| Mutates CLI store via `prune_ghost_sessions()` and deletes legacy files via `os.remove()` | Strictly read-only on source store; never deletes user files |

---

## 2. On-Disk Storage Architecture

Default base directory: `~/.gemini/`

```text
~/.gemini/
├── config/
│   └── projects/
│       ├── <project-uuid>.json         # Desktop workspace/sidecar projects
│       ├── default-cli-project.json    # CLI sentinel project
│       └── outside-of-project.json     # Optional Desktop sentinel project
├── antigravity/                        # Desktop store (app_data_dir = "antigravity")
│   ├── conversation_summaries.db       # SQLite (WAL mode when Desktop is running)
│   ├── agyhub_summaries_proto.pb       # Protobuf summary + mtime cache
│   ├── conversations/
│   │   ├── <cid>.db                    # Per-conversation SQLite trajectory DB (+ -wal/-shm)
│   │   └── <legacy-cid>.pb             # Legacy protobuf trajectory (read-only/skipped)
│   ├── brain/<cid>/                    # Artifacts, .system_generated/, .user_uploaded/, scratch/
│   ├── annotations/<cid>.pbtxt         # Text-format protobuf annotations (title, view time, preset)
│   └── daemon/hub_<port>.json          # Live Desktop language server discovery files
├── antigravity-cli/                    # CLI store (app_data_dir = "antigravity-cli")
│   ├── conversation_summaries.db       # SQLite
│   ├── jetbox_summaries_proto.pb       # Protobuf summary cache
│   ├── conversations/<cid>.db          # Per-conversation SQLite trajectory DB
│   ├── brain/<cid>/                    # Artifacts, .system_generated/, .user_uploaded/, scratch/
│   ├── annotations/<cid>.pbtxt         # Text-format protobuf annotations (title)
│   └── daemon/hub_<port>.json          # Live CLI daemon discovery files (when active)
└── agy-sync/                           # Tool-owned state (outside both watched stores)
    ├── state.json                      # Sync lineage ledger
    └── backups/<timestamp>/            # Pre-write snapshots of target index DB & proto cache
```

### Why Deterministic UUID Remapping Is Required

Antigravity Desktop's `language_server` runs two `fsnotify` watchers simultaneously:
1. `~/.gemini/antigravity/conversations` (Desktop, `source = 1` in trajectory / `""` in summary)
2. `~/.gemini/antigravity-cli/conversations` (CLI, `source = 17` / `"CORTEX_TRAJECTORY_SOURCE_CLI"`)

Both watchers populate the same in-memory `Store.summaries[cid]` map. If a synced copy in `~/.gemini/antigravity/conversations/` reused the same UUID as `~/.gemini/antigravity-cli/conversations/`, the CLI watcher would overwrite `source = CORTEX_TRAJECTORY_SOURCE_CLI` on startup and hide it from Desktop's project sidebar. Conversely, reusing a Desktop UUID inside `~/.gemini/antigravity-cli/conversations/` risks colliding with Desktop's cross-store mirror rows in CLI's `conversation_summaries.db`.

Therefore, every synced copy receives a deterministic UUID5 distinct from its origin UUID.

---

## 3. Exact SQLite Schemas & Field Mappings

All schemas below were verified directly against live local databases.

### 3.1 `conversation_summaries.db` (Identical Schema in Both Stores)

#### Table `conversation_summaries`

```sql
CREATE TABLE conversation_summaries (
    conversation_id            TEXT PRIMARY KEY,
    title                      TEXT NOT NULL DEFAULT "",
    preview                    TEXT NOT NULL DEFAULT "",
    step_count                 INTEGER NOT NULL DEFAULT 0,
    last_modified_time         DATETIME NOT NULL,
    workspace_uris             TEXT NOT NULL,
    status                     TEXT NOT NULL DEFAULT "",
    source                     TEXT NOT NULL DEFAULT "",
    project_id                 TEXT NOT NULL DEFAULT "",
    agent_name                 TEXT NOT NULL DEFAULT "",
    parent_conversation_id     TEXT NOT NULL DEFAULT "",
    nesting_depth              INTEGER NOT NULL DEFAULT 0,
    battle_id                  TEXT NOT NULL DEFAULT "",
    winning_conversation_id    TEXT NOT NULL DEFAULT "",
    not_fully_idle             NUMERIC NOT NULL DEFAULT false,
    killed                     NUMERIC NOT NULL DEFAULT false,
    last_user_input_time       DATETIME NOT NULL,
    last_user_input_step_index INTEGER NOT NULL DEFAULT -1,
    app_data_dir               TEXT NOT NULL DEFAULT "",
    raw_summary                BLOB,
    group_id                   TEXT NOT NULL DEFAULT ""
);
```

Indexes:
- `idx_conversation_summaries_last_modified_time ON conversation_summaries(last_modified_time)`
- `idx_conversation_summaries_last_user_input_time ON conversation_summaries(last_user_input_time)`

#### Table `conversation_parents`

```sql
CREATE TABLE conversation_parents (
    conversation_id TEXT PRIMARY KEY,
    parent_id       TEXT NOT NULL
) WITHOUT ROWID;
```

#### Virtual Table `conversations_fts`

```sql
CREATE VIRTUAL TABLE conversations_fts USING fts5(
    conversation_id UNINDEXED,
    chunk_index UNINDEXED,
    chunk_first_step UNINDEXED,
    chunk_last_step UNINDEXED,
    last_modified_time UNINDEXED,
    step_count UNINDEXED,
    last_step_created_at UNINDEXED,
    archived UNINDEXED,
    user_step_byte_offsets UNINDEXED,
    agent_step_byte_offsets UNINDEXED,
    title,
    workspace,
    project,
    user_body,
    agent_body,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '1 2 3'
);
```

Metadata rows use `chunk_index = -1` with `title`, `workspace` (folder basename), and `project` (project display name, e.g. `"CLI Project"` or Desktop project name).

### 3.2 Native Field Values: Desktop vs CLI

| Field / Artifact | Native Desktop (`antigravity`) | Native CLI (`antigravity-cli`) |
| :--- | :--- | :--- |
| `conversation_summaries.source` | `""` (empty string) | `""` (empty string) |
| `conversation_summaries.app_data_dir` | `"antigravity"` | `"antigravity-cli"` |
| `conversation_summaries.project_id` | Desktop project UUID or `"outside-of-project"` | `"default-cli-project"` |
| `conversation_summaries.status` | `"CASCADE_RUN_STATUS_IDLE"` (synced copies always set idle) | `"CASCADE_RUN_STATUS_IDLE"` |
| `conversation_summaries.raw_summary` field `20` (`source`) | Omitted | Omitted |
| `conversations/<cid>.db` -> `trajectory_meta.source` | `1` | `17` (`CORTEX_TRAJECTORY_SOURCE_CLI`) |
| `conversations/<cid>.db` -> `trajectory_meta.trajectory_type` | `4` (`CORTEX_TRAJECTORY_TYPE_CASCADE`) | `4` (`CORTEX_TRAJECTORY_TYPE_CASCADE`) |
| `trajectory_metadata_blob` field `18` (`projectId`) | Desktop project UUID or `"outside-of-project"` | `"default-cli-project"` |
| Summary proto cache file | `agyhub_summaries_proto.pb` (fields `1` + `2`) | `jetbox_summaries_proto.pb` (field `1`, preserve `2` if present) |
| `annotations/<cid>.pbtxt` | `title:"..."  last_user_view_time:{...}` | `title:"..."` |
| `conversations_fts.project` (at `chunk_index = -1`) | Target Desktop project `name` | `"CLI Project"` |

**Important real-world cross-store mirror rows to filter out during discovery**:
- In Desktop's `conversation_summaries.db`, CLI's sessions appear as mirrors with `source = 'CORTEX_TRAJECTORY_SOURCE_CLI'`, `project_id = 'default-cli-project'`, `app_data_dir = 'antigravity'`, and NO `.db` file in `antigravity/conversations/`.
- In CLI's `conversation_summaries.db`, Desktop's sessions appear as mirrors with `app_data_dir = 'antigravity'`, `raw_summary IS NULL`, `status = ''`, and NO `.db` file in `antigravity-cli/conversations/`.
- **Discovery rule**: A row in `store` is a valid native session in `store` if and only if:
  1. `store/conversations/<cid>.db` exists on disk (excludes mirrors and legacy `.pb`-only entries; legacy `.pb` files are reported as skipped/unsupported).
  2. For Desktop source: `source != 'CORTEX_TRAJECTORY_SOURCE_CLI'`.
  3. For CLI source: `app_data_dir != 'antigravity'`.
  4. Not an uninitialized ghost: not (`step_count == 0` and empty `title` and empty `preview`) and not `last_modified_time.startswith('0001')`.

### 3.3 Per-Conversation `conversations/<cid>.db` Schema

```sql
CREATE TABLE trajectory_meta (
    trajectory_id   TEXT PRIMARY KEY,
    cascade_id      TEXT,
    trajectory_type INTEGER,
    source          INTEGER
);

CREATE TABLE trajectory_metadata_blob (
    id   TEXT DEFAULT "main" PRIMARY KEY,
    data BLOB
);

CREATE TABLE steps (
    idx               INTEGER PRIMARY KEY,
    step_type         INTEGER NOT NULL DEFAULT 0,
    status            INTEGER NOT NULL DEFAULT 0,
    has_subtrajectory NUMERIC NOT NULL DEFAULT false,
    metadata          BLOB,
    error_details     BLOB,
    permissions       BLOB,
    task_details      BLOB,
    render_info       BLOB,
    step_payload      BLOB,
    step_format       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_steps_status ON steps(status);
CREATE INDEX idx_steps_step_type ON steps(step_type);

CREATE TABLE gen_metadata (
    idx  INTEGER PRIMARY KEY,
    data BLOB,
    size INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE executor_metadata (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);

CREATE TABLE parent_references (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);

CREATE TABLE battle_mode_infos (
    idx  INTEGER PRIMARY KEY,
    data BLOB
);
```

**Critical notes verified on local data**:
- `steps.step_format`: Always `0` (raw protobuf) in all observed Desktop and CLI DBs. If `step_format != 0`, do not attempt raw protobuf parsing on `step_payload`; preserve verbatim and log a warning.
- `gen_metadata.size`: Does NOT equal `len(data)` (it tracks a separate metric). Never overwrite `size` when rewriting `gen_metadata.data`.
- `trajectory_meta.trajectory_id`: Distinct UUID from `cascade_id`; kept intact (only `cascade_id` and `source` are updated).

### 3.4 How `agy` CLI Lists & Resumes Conversations

Verified via `agy --help` and `agy conversations list`:
- `agy conversations list [--limit N] [--sort size|age]` enumerates `.db` files in `~/.gemini/antigravity-cli/conversations/` and reads their titles/status from CLI's summary/annotations store.
- `agy -r <cid>` / `agy --resume <cid>` / `agy --conversation <cid>` resumes a conversation by its UUID in `~/.gemini/antigravity-cli/conversations/<cid>.db`.
- `agy -c` / `agy --continue` resumes the most recently modified conversation in the CLI store.

---

## 4. Exact Protobuf Wire Layouts & Safe Rewriting

### 4.1 `raw_summary` (`TrajectorySummary`) Wire Map

| Field | Wire Type | Semantic Meaning | Sync Transform |
| :---: | :---: | :--- | :--- |
| `1` | `2` (string) | `summary` (display title/summary) | Set to resolved `title` (root) or preserve (subagent) |
| `2` | `0` (varint) | `stepCount` | Preserve |
| `3` | `2` (msg) | `lastModifiedTime` (`f1`=seconds, `f2`=nanos) | Preserve |
| `4` | `2` (string) | `trajectoryId` (36-char UUID) | Preserve |
| `5` | `0` (varint) | `status` (`1` = IDLE) | Set to `1` (IDLE) |
| `7` | `2` (msg) | `createdTime` (`f1`=seconds, `f2`=nanos) | Preserve |
| `9` | `2` (msg) | `workspaces` (`f1`=folderUri, `f2`=gitRootUri, `f3`=repoInfo, `f4`=branch) | Preserve (or set `f1`/`f2` from target project `folderUri` if empty on `cli->desktop`) |
| `10` | `2` (msg) | `lastUserInputTime` (`f1`=seconds, `f2`=nanos) | Preserve |
| `15` | `2` (msg) | `annotations` (`f1`=title, `f7`=last_user_view_time) | Set `f1` to `title` for root sessions; preserve other subfields |
| `16` | `0` (varint) | `lastUserInputStepIndex` | Preserve |
| `17` | `2` (msg) | `trajectoryMetadata` (same schema as `trajectory_metadata_blob`) | Rewrite `f5`, `f6`, `f7`, `f18` (see 4.2) |
| `20` | `0` (varint) | `source` enum (`17` = CLI) | **Strip/omit** for both Desktop target and CLI native store |
| `22` | `0` (varint) | `trajectoryType` (`4` = CASCADE) | Preserve (`4`) |
| `23` | `0` (varint) | Subagent/aux flag | Preserve |
| `28` | `0` (varint) | Format/schema version (`4`) | Preserve |

### 4.2 `trajectory_metadata_blob` Wire Map

| Field | Wire Type | Semantic Meaning | Sync Transform |
| :---: | :---: | :--- | :--- |
| `1` | `2` (msg) | Workspace & git repo info (`f1`=folderUri, `f2`=gitRootUri, `f3`=repo, `f4`=branch) | Preserve; rewrite any embedded UUID/brain paths |
| `2` | `2` (msg) | `createdTime` | Preserve |
| `3` | `2` (string) | `initializationStateId` | Preserve (or remap if in `id_map`) |
| `4` | `2` (msg) | Agent definition (`f1`=agent_name, `f7`=config, `f8`=description) | Preserve; rewrite any embedded UUID/brain paths |
| `5` | `2` (string) | `parentConversationId` (present on subagents) | Remap via `id_map` |
| `6` | `2` (string) | `rootConversationId` (root UUID on root and all descendants) | Remap via `id_map` |
| `7` | `2` (string) | `workspaceUris` (repeated) | On `cli->desktop`: update/ensure target project `folderUri` if set; on `desktop->cli`: preserve |
| `8` | `2` (msg) | Subagent invocation metadata (`f1`=name, `f2`=role, `f3`=prompt, `f12`=mode) | Preserve; rewrite any embedded UUID/brain paths |
| `10` | `2` (msg) | Sandbox / identity config | Preserve; rewrite any embedded UUID/brain paths |
| `17` | `0` (varint) | `nestingDepth` (present on subagents, e.g. `1`) | Preserve |
| `18` | `2` (string) | `projectId` | Set to target `project_id` (Desktop project UUID or `"default-cli-project"`) |
| `25` | `0` (varint) | Version/flag (`1`) | Preserve |

### 4.3 Summary Proto Cache Files

- **Desktop `agyhub_summaries_proto.pb`**:
  - Repeated field `1` (wire type `2`, map entry): `f1` (string) = `conversation_id`, `f2` (bytes) = `raw_summary`.
  - Repeated field `2` (wire type `2`, map entry): `f1` (string) = `conversation_id`, `f2` (varint) = `file_mod_time_sec` (Unix seconds of `conversations/<cid>.db`).
- **CLI `jetbox_summaries_proto.pb`**:
  - Repeated field `1` (wire type `2`, map entry): `f1` (string) = `conversation_id`, `f2` (bytes) = `raw_summary`.
  - Preserve any other top-level fields (including `f2` if ever present) untouched.

Both files are updated by parsing all top-level entries into ordered maps, upserting the synced `dst_cid` entry (and `mtime_sec` for Desktop), serializing to `<file>.tmp.<pid>`, and atomically replacing via `os.replace()`.

### 4.4 Safe Length-Prefixed Protobuf Rewriting Algorithm

Local inspection confirmed that brain directory paths appear hundreds of times inside binary protobuf blobs:
- `steps.step_payload` (375 hits in CLI, 61 in Desktop)
- `steps.metadata` (33 in CLI, 6 in Desktop)
- `steps.task_details` (5 in CLI, 1 in Desktop)
- `gen_metadata.data` (14 in CLI, 6 in Desktop)
- `executor_metadata.data` (55 in CLI, 20 in Desktop)

Because `antigravity-cli/brain/<uuid>` (58 bytes) and `antigravity/brain/<uuid>` (54 bytes) differ in length by **4 bytes**, raw `bytes.replace()` corrupts the enclosing protobuf length varints.

#### Replacement Table Construction (per conversation tree)

For a tree with `id_map: dict[str, str]`, build ordered `(old_bytes, new_bytes)` pairs sorted longest-first:
1. Full path pairs (POSIX and platform-native):
   - `<src_dir>/brain/<old_cid>` -> `<dst_dir>/brain/<new_cid>`
   - `file://<src_dir>/brain/<old_cid>` -> `file://<dst_dir>/brain/<new_cid>`
2. Relative store-dir pairs:
   - `<src_dir_name>/brain/<old_cid>` -> `<dst_dir_name>/brain/<new_cid>` (e.g. `antigravity-cli/brain/<old>` <-> `antigravity/brain/<new>`)
3. Bare UUID pairs (36 bytes -> 36 bytes):
   - `<old_cid>` -> `<new_cid>`

Note: Never blindly replace bare `antigravity-cli` outside a `/brain/<old_cid>` path, because user prompts and command outputs legitimately discuss `~/.gemini/antigravity-cli` as text.

#### Recursive Wire Rewriter (`rewrite_proto_bytes(data, replacements)`)

```text
function rewrite_proto_bytes(data: bytes, replacements: list[tuple[bytes, bytes]]) -> tuple[bytes, bool]:
    if not data or not any(old in data for old, _ in replacements):
        return data, False   # Fast-path: zero work if no target bytes appear

    fields = try_parse_proto_strict(data)
    if fields is None:
        # Not a valid protobuf message; apply ONLY length-invariant (len(old) == len(new))
        # replacements if safe, otherwise return unchanged.
        return data, False

    changed = False
    out_fields = []
    for field_num, wire_type, val in fields:
        if wire_type != 2 or not any(old in val for old, _ in replacements):
            out_fields.append((field_num, wire_type, val))
            continue

        # Decide whether `val` is a nested protobuf message or a leaf string/bytes field.
        # Heuristic: try strict nested proto parse ONLY if `val` is not valid UTF-8 text.
        # (Valid UTF-8 strings containing brain paths or UUIDs are leaf string fields,
        #  never nested messages, because ASCII path chars rarely form valid proto tags
        #  consuming exact length; checking UTF-8 first prevents false-positive recursion.)
        if is_valid_utf8_text(val):
            new_val = apply_replacements(val, replacements)
            if new_val != val:
                changed = True
            out_fields.append((field_num, wire_type, new_val))
        else:
            nested_val, nested_changed = rewrite_proto_bytes(val, replacements)
            if nested_changed:
                changed = True
                out_fields.append((field_num, wire_type, nested_val))
            else:
                # Fallback: nested parse failed or only raw bytes matched
                # Try strict nested parse check; if not proto, rewrite leaf bytes safely
                if try_parse_proto_strict(val) is None:
                    new_val = apply_replacements(val, replacements)
                    if new_val != val:
                        changed = True
                    out_fields.append((field_num, wire_type, new_val))
                else:
                    out_fields.append((field_num, wire_type, val))

    if not changed:
        return data, False
    return serialize_fields(out_fields), True
```

**Strict protobuf parser validation (`try_parse_proto_strict`)**:
- Every tag must have `field_num >= 1` and `wire_type in (0, 1, 2, 5)`.
- Every varint must terminate within 10 bytes and within bounds.
- Every length-delimited field (`wire_type == 2`) must have `idx + length <= end`.
- Parsing must consume the entire buffer (`idx == end`) with at least 1 field.

**Columns rewritten in `conversations/<dst_cid>.db`**:
- `trajectory_metadata_blob.data` (plus structured field updates for `f5`, `f6`, `f7`, `f18`)
- `steps.metadata`, `steps.step_payload` (only when `step_format == 0`), `steps.error_details`, `steps.permissions`, `steps.task_details`, `steps.render_info`
- `gen_metadata.data` (leaving `gen_metadata.size` untouched)
- `executor_metadata.data`
- `parent_references.data`
- `battle_mode_infos.data`

---

## 5. Deterministic UUID Mapping & Anti-Loop Lineage

### 5.1 Deterministic UUID5 Mapping

```python
def map_cid(cid: str, direction: Direction) -> str:
    if direction == Direction.CLI_TO_DESKTOP:
        # Compatible with agy-session-migrator so existing migrated sessions are recognized
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"antigravity-desktop:{cid}"))
    elif direction == Direction.DESKTOP_TO_CLI:
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"antigravity-cli:{cid}"))
    raise ValueError(f"Unsupported single direction: {direction}")
```

### 5.2 Two-Layer Anti-Loop Lineage

If session `C` in CLI is synced to Desktop as `D = map_cid(C, CLI_TO_DESKTOP)`, a subsequent `desktop-to-cli` or `both` run MUST NOT treat `D` as a new Desktop session and sync it back to CLI as `C' = map_cid(D, DESKTOP_TO_CLI)`.

`agy-sync` enforces anti-loop protection with two independent layers:

#### Layer 1: Persistent Sync Ledger (`~/.gemini/agy-sync/state.json`)

Schema (version 1):
```json
{
  "version": 1,
  "records": {
    "cli:<origin_cid>": {
      "origin_store": "cli",
      "origin_cid": "<origin_cid>",
      "mirror_store": "desktop",
      "mirror_cid": "<mirror_cid>",
      "tree_root_origin_cid": "<root_origin_cid>",
      "target_project_id": "<project_id>",
      "source_step_count": 42,
      "source_last_modified_time": "2026-12-03 17:19:13.590258+00:00",
      "source_mtime_ns": 1796318353590258000,
      "mirror_step_count": 42,
      "mirror_last_modified_time": "2026-12-03 17:19:13.590258+00:00",
      "synced_at": "2026-12-04T01:00:00Z"
    }
  }
}
```
The ledger is written atomically (`state.json.tmp.<pid>` -> `os.replace()`) ONLY after a real sync succeeds (never during `--dry-run`).

#### Layer 2: Stateless Reverse-Map Detection (Fallback)

Even if `state.json` is deleted or a session was previously migrated by `agy-session-migrator`, before planning `src_store -> dst_store`:
1. Enumerate all native conversation IDs `dst_cids` in `dst_store`.
2. Compute the reverse-lookup set: `mirrors_from_dst = {map_cid(x, reverse(direction)): x for x in dst_cids}`.
3. If a candidate `src_cid` is in `mirrors_from_dst`, it is definitively a mirror of `origin_cid = mirrors_from_dst[src_cid]` in `dst_store`. Its target UUID is always `origin_cid` (never `map_cid(src_cid, direction)` / `A''`). Because no ledger watermark exists to prove `origin_cid` is unmodified, if the mirror has newer steps/descendants it is classified as `CONFLICT` (overridable only with `--force`); if unchanged it is `UP_TO_DATE`.

### 5.3 Session Classification, Fast-Forward Back-Sync & Idempotent Re-Sync Rules

Unified tree ID resolution (`resolve_tree_id_map`) maps every node in a candidate root tree before classification:
- Known mirrors (via `ledger.get_by_mirror` or `reverse_mirrors`) map back to their exact target-store UUID (`origin_cid`).
- Known origins (via `ledger.get_by_origin`) map to their recorded `mirror_cid`.
- Brand-new nodes (including newly spawned subagents on a mirror side) map deterministically via `map_cid(cid, direction)` and are recorded in the ledger so future syncs in the opposite direction map them back cleanly without duplicating.

For each candidate root session `S` in `src_store` (syncing `src -> dst`):

| Classification | Condition | Action |
| :--- | :--- | :--- |
| `CREATE` | Target UUID does not exist in `dst_store` (new session or back-sync restore of deleted origin) | Sync full tree (`S` + all recursive descendants) |
| `UPDATE` (forward) | `S` is an origin, `dst_cid` exists, `dst` has NOT diverged since ledger watermark, and `S` (or any descendant) is newer/added | Re-sync updated tree into `dst_cid` in place |
| `UPDATE` (back-sync, `is_back_sync=True`) | `S` is a known mirror of `origin_cid` with a ledger record proving `origin_cid` (and its synced descendants) are untouched, and `S` (or any descendant) has newer steps/mtime or a new subagent | Fast-forward back-sync `S -> origin_cid` in place; preserve Desktop `project_id`/`folder_uri` unless `--project` is passed; update the existing ledger record watermarks in place |
| `UP_TO_DATE` | Target exists and source/mirror has no newer steps, timestamps, or descendants (and `--force` not set) | Skip cleanly (never creates `A''`) |
| `CONFLICT` | Both origin and mirror modified since last sync, OR stateless back-sync where mirror changed but no ledger watermark exists to prove origin is untouched | Skip by default with warning; overwrite only with `--force` |

When `--direction both` is invoked:
1. Run discovery on both stores once.
2. Plan `cli -> desktop` (including any `CLI mirror -> Desktop origin` back-syncs). Record all target Desktop UUIDs planned for write (`planned_desktop_cids`) or reported as conflicted (`conflicted_desktop_cids`).
3. Plan `desktop -> cli`, immediately skipping any Desktop root already in `planned_desktop_cids` or `conflicted_desktop_cids` so both directions never collide on the same pair in one run.
4. Execute planned actions in deterministic order, updating existing ledger records in place for mirror nodes so unlimited `CLI <-> Desktop` ping-pong works seamlessly.

---

## 6. Project Discovery & Resolution

Project JSON files live in `~/.gemini/config/projects/*.json`.

### 6.1 Observed Schemas

1. **Direct `folderUri`** (e.g. `11111111-2222-3333-4444-555555555555.json`):
   ```json
   {
     "id": "11111111-2222-3333-4444-555555555555",
     "name": "my-workspace",
     "projectResources": {
       "resources": [{ "folderUri": "file:///Users/alice/workspace" }]
     }
   }
   ```
2. **Git folder (`gitFolder.folderUri`)**:
   ```json
   {
     "projectResources": {
       "resources": [{ "gitFolder": { "folderUri": "file:///path/to/repo" } }]
     }
   }
   ```
3. **Sidecar / no folder resources** (e.g. `66666666-7777-8888-9999-aaaaaaaaaaaa.json`):
   ```json
   {
     "id": "66666666-7777-8888-9999-aaaaaaaaaaaa",
     "name": "swarm/swarm_board",
     "projectResources": {},
     "sidecar": { "sidecarId": "swarm/swarm_board" }
   }
   ```
4. **Sentinel projects**:
   - `default-cli-project.json` (`id = "default-cli-project"`, `name = "CLI Project"`)
   - `outside-of-project.json` (`id = "outside-of-project"`)

### 6.2 Discovery & Matching Rules

- Extract all folder URIs from `projectResources.resources`: check both `res.get("folderUri")` and `res.get("gitFolder", {}).get("folderUri")`.
- Normalize paths via `file_uri_to_path()` (preserving leading `/` on POSIX, handling `file:///C:/...` on Windows, unquoting percent-encoding, case-folding on macOS/Windows).
- Sentinel projects are tagged `is_sentinel=True` so they are excluded from Desktop workspace matching but available as explicit targets.
- **Project resolution for `CLI -> Desktop`**:
  1. If `--project <id-or-name>` is passed, resolve it unambiguously (error if unknown).
  2. Otherwise, match the session's `workspace_uris` against non-sentinel Desktop projects using **exact normalized path match first**, then **longest-prefix ancestor path match** (ensuring path-segment boundary matching, e.g., `/Users/alice/workspace/app` matches `/Users/alice/workspace` only at `/` boundary, never `/Users/alice/workspace2`).
  3. If no Desktop project matches, assign `project_id = "outside-of-project"` and emit a note in the plan output.
- **Project resolution for `Desktop -> CLI`**:
  - Default target `project_id` is `"default-cli-project"` (with FTS project name `"CLI Project"`), preserving the session's original `workspace_uris`.

---

## 7. Recursive Subagent Tree Discovery & Sync

1. **Graph construction** (read-only on source store):
   - Edge source 1: `conversation_summaries.parent_conversation_id` (non-empty).
   - Edge source 2: `conversation_parents` table (`conversation_id -> parent_id`).
   - Edge source 3 (fallback for any `.db` file missing from `conversation_summaries`): read `trajectory_metadata_blob` field `5` (`parentConversationId`) and field `6` (`rootConversationId`).
2. **Root identification**: Sessions with no parent (`parent_conversation_id == ""` and not present as child in `conversation_parents` and `nesting_depth == 0`).
3. **Recursive traversal**: For each selected root `R`, run BFS over `children_by_parent` with a `visited` set (preventing infinite loops on malformed graphs) to collect all descendants at depths `1, 2, ..., k` in topological (parent-before-child) order.
4. **Unified `id_map`**: Compute `id_map = {c: map_cid(c, direction) for c in [R] + descendants}` before transforming any node.
5. **Per-node sync**:
   - Copy and transform `conversations/<c>.db` -> `conversations/<dst_c>.db` using the full tree `id_map` and brain path replacements.
   - Copy `brain/<c>/` -> `brain/<dst_c>/` (skipping symlinks/sockets/FIFOs safely; `dirs_exist_ok=True`).
   - Copy or generate `annotations/<c>.pbtxt` -> `annotations/<dst_c>.pbtxt` (remapping any embedded UUIDs/paths if present; generating `title:"..."` if missing on root).
   - For root sessions on `cli -> desktop`, ensure a checkpoint title step (`step_type == 23`, `status == 3`, `f30.f4 = title`) exists in steps `0..49` if not already present (preserving Desktop's `computeCascadeTitle` fallback).
6. **Index sync (for root AND every descendant)**:
   - Upsert row in target `conversation_summaries` with remapped `conversation_id`, remapped `parent_conversation_id` (empty for root), preserved `nesting_depth` and `agent_name`, target `app_data_dir`, `source = ""`, target `project_id`, `status = "CASCADE_RUN_STATUS_IDLE"`, and transformed `raw_summary`.
   - For every descendant `c` with parent `p`, upsert `(id_map[c], id_map[p])` into target `conversation_parents`.
   - Upsert/update `conversations_fts` metadata row (`chunk_index = -1`) for root sessions so search reflects the synced title/project/workspace.
   - Upsert `dst_c` into target proto cache (`agyhub_summaries_proto.pb` or `jetbox_summaries_proto.pb`).

---

## 8. WAL-Safe Copying, Atomic Writes & Daemon Safety

### 8.1 WAL-Safe SQLite Copy & Transformation

Never use `shutil.copy2()` on SQLite files. Instead:

```python
src_con = sqlite3.connect(f"file:{src_db_path}?mode=ro", uri=True)
tmp_db_path = dst_conv_dir / f".{dst_cid}.db.tmp.{os.getpid()}"
dst_con = sqlite3.connect(str(tmp_db_path))
try:
    src_con.backup(dst_con)
    # Apply trajectory_meta, trajectory_metadata_blob, steps, gen_metadata,
    # executor_metadata, parent_references, battle_mode_infos transforms on dst_con
    dst_con.commit()
    check = dst_con.execute("PRAGMA integrity_check").fetchone()
    if not check or check[0] != "ok":
        raise RuntimeError(f"Integrity check failed for {dst_cid}: {check}")
finally:
    dst_con.close()
    src_con.close()
os.replace(tmp_db_path, dst_db_path)
```

If an error occurs at any point, remove `tmp_db_path` in `except` so no partial `.db` is ever visible in `conversations/`.

### 8.2 Pre-Write Backups

Before mutating target index files (`conversation_summaries.db` and `agyhub_summaries_proto.pb` / `jetbox_summaries_proto.pb`), snapshot them into `~/.gemini/agy-sync/backups/<YYYYMMDD_HHMMSS>/<target_store>/` using `sqlite3.Connection.backup()` for the SQLite DB and `shutil.copy2()` for the proto cache. In addition, whenever an `UPDATE` action (forward or back-sync) is about to replace an existing `conversations/<dst_cid>.db`, snapshot that existing `.db` via `sqlite3.Connection.backup()` into `~/.gemini/agy-sync/backups/<YYYYMMDD_HHMMSS>/<target_store>/conversations/<dst_cid>.db` before atomic replacement. Keep backups opt-out via `--no-backup`.

### 8.3 Daemon & Live-Hub Safety Policy

#### Detection

1. **Desktop hub detection** (`detect_desktop_hub(desktop_dir)`):
   - Scan `<desktop_dir>/daemon/hub_*.json` sorted by mtime descending.
   - Each JSON has `{"pid": int, "httpsPort": int, "httpPort": int, "lsVersion": str, "csrfToken": str}`.
   - Verify PID is alive (`os.kill(pid, 0)` on POSIX / `OpenProcess` on Windows), process name is NOT `agy` / `agy.exe`, and `127.0.0.1:<httpPort>` accepts TCP connections.
   - Optionally confirm liveness via `POST /exa.language_server_pb.LanguageServerService/GetWorkspaceInfos` with `x-codeium-csrf-token` (using proxy-free `urllib` opener).
2. **CLI daemon detection** (`detect_cli_daemons(cli_dir)`):
   - Scan `<cli_dir>/daemon/hub_*.json` for alive PIDs.
   - Also check if `<cli_dir>/conversation_summaries.db-wal` exists with a recent active lock/process.

#### Guardrails Matrix

| Target Store | Target Daemon State | Default Behavior | Supported Override |
| :--- | :--- | :--- | :--- |
| Desktop (`cli->desktop`) | **Offline** | Safe full offline atomic sync (DBs, brain, annotations, `conversation_summaries.db`, `agyhub_summaries_proto.pb`) | N/A |
| Desktop (`cli->desktop`) | **Running** | **Block & explain**: refuse direct SQLite/proto writes to avoid racing Desktop's live WAL & in-memory cache | `--live-rpc`: write `conversations/<dst_cid>.db` atomically + `brain/` + `annotations/`, wait briefly for fsnotify (`0.5s`), then register via `JetboxWriteSummary` + `UpdateConversationAnnotations` RPCs ONLY (skipping direct writes to `conversation_summaries.db` and `agyhub_summaries_proto.pb`!) |
| CLI (`desktop->cli`) | **Offline** | Safe full offline atomic sync (DBs, brain, annotations, `conversation_summaries.db`, `jetbox_summaries_proto.pb`) | N/A |
| CLI (`desktop->cli`) | **Running** | **Block & explain**: ask user to exit active `agy` sessions first | `--allow-live` (explicit user opt-in with warning) |

Source store safety: reading from a live source store is safe because `sqlite3.connect("file:...?mode=ro", uri=True)` + `Connection.backup()` reads a consistent WAL snapshot without mutating the source.

---

## 9. Strict `--dry-run` Mode

- `agy-sync plan` is ALWAYS dry-run (read-only).
- `agy-sync sync --dry-run` (or `-n`) runs the exact same planning, project resolution, recursive tree discovery, anti-loop classification, and daemon checks, prints the full action table (or `--json` report), and exits `0` with **zero writes** to `~/.gemini/` or `state.json`.
- Dry-run output shows for each session:
  - Direction (`CLI -> Desktop` or `Desktop -> CLI`)
  - Action (`NEW`, `UPDATE`, `UP_TO_DATE`, `MIRROR_SKIP`, `DIVERGED`, `UNSUPPORTED_LEGACY_PB`)
  - Origin CID -> Target CID
  - Title, step count, descendant count, resolved target project, and reason.

---

## 10. CLI Interface & Python Module Architecture

### 10.1 CLI Commands & Flags

Entry point: `agy-sync` (also runnable as `python -m agy_sync`).

Subcommands:
- `agy-sync status` — Show detected store paths, Desktop/CLI daemon status, session counts, and sync lineage summary (read-only).
- `agy-sync projects` — List discovered projects from `~/.gemini/config/projects/` with normalized paths and types (read-only).
- `agy-sync plan [options]` — Compute and display the sync plan without writing anything (read-only).
- `agy-sync sync [options]` — Execute the sync plan (supports `--dry-run` / `-n`).

Common options for `plan` and `sync`:
- `-d, --direction {cli-to-desktop,desktop-to-cli,both}` (default: `both`)
- `-s, --session <cid>` (repeatable; filter to specific root conversation IDs)
- `-p, --project <id-or-name>` (override target Desktop project for `cli-to-desktop`)
- `-n, --dry-run` (for `sync`: plan only, zero writes)
- `--force` (re-sync `UP_TO_DATE` or overwrite `DIVERGED` mirrors)
- `--live-rpc` (for `cli-to-desktop` when Desktop daemon is running)
- `--allow-live` (explicit override when CLI daemon is detected)
- `--no-backup` (skip pre-write target index backups)
- `--json` (machine-readable JSON output)
- `--cli-dir`, `--desktop-dir`, `--config-dir`, `--state-file` (custom path overrides for testing/non-standard installs)

### 10.2 Package Layout under `src/agy_sync/`

```text
agy-sync/
├── pyproject.toml
├── docs/
│   └── DESIGN.md
├── src/
│   └── agy_sync/
│       ├── __init__.py       # Package version & public exports
│       ├── __main__.py       # `python -m agy_sync` entry point
│       ├── models.py         # Frozen dataclasses & enums (StoreKind, Direction, SyncAction, SessionRecord, SessionTree, SyncPlanItem, SyncPlan, DaemonInfo, SyncResult)
│       ├── paths.py          # StorePaths, file_uri_to_path, normalize_path, default ~/.gemini path resolution
│       ├── projects.py       # discover_projects, resolve_desktop_project, longest-prefix workspace matching
│       ├── protobuf.py       # Varint codec, strict parser, recursive wire-safe rewriter, raw_summary & trajectory_metadata_blob transforms, proto cache updater
│       ├── sqlite_store.py   # Read-only store queries, WAL-safe backup+transform for conv DBs, conversation_summaries/conversation_parents/conversations_fts upserts, checkpoint title helper
│       ├── lineage.py        # Deterministic UUID5 map_cid, SyncLedger (state.json), stateless reverse-map anti-loop detection, session classification
│       ├── daemon.py         # Cross-platform PID/port checks, Desktop/CLI hub detection, JetboxWriteSummary & UpdateConversationAnnotations RPC clients
│       ├── planner.py        # Recursive subagent tree builder & pure read-only build_sync_plan()
│       ├── executor.py       # Pre-write backup, atomic staging, offline vs live-RPC execution, ledger commit
│       └── cli.py            # argparse CLI, human table formatter, JSON output formatter
└── tests/
    ├── conftest.py           # Synthetic temporary store fixtures mirroring exact real schemas (NEVER touches ~/.gemini)
    ├── test_protobuf.py      # Wire round-trip, variable-length brain path rewriting, strict parse fallback
    ├── test_projects.py      # gitFolder, direct folderUri, sidecar, sentinel, longest-prefix matching
    ├── test_lineage.py       # Deterministic UUID5, anti-loop with & without state.json, divergence & idempotent re-sync
    ├── test_sqlite_store.py  # WAL-mode DB backup fidelity, subagent tree DB rewrites, integrity checks
    ├── test_planner_exec.py  # End-to-end bidirectional sync, multi-level subagent trees, strict dry-run zero-write verification, daemon guardrails
    └── test_cli.py           # CLI subcommands & --json output tests
```

### 10.3 Verification & Safety Testing Requirements

1. **Test isolation**: All automated tests operate exclusively on `tmp_path` synthetic fixtures mirroring the exact schemas in Section 3. No test may ever read from or write to `~/.gemini/`.
2. **Dry-run verification**: Automated test asserts that `sync --dry-run` against read-only fixture directories (or verified via recursive mtime/hash snapshot before & after) performs zero writes.
3. **Round-trip anti-loop test**: Sync `CLI -> Desktop`, then run `both` again; assert 0 new copies created on second pass, and assert that appending steps to the CLI origin triggers `UPDATE` on the existing Desktop mirror without creating a new UUID.
4. **Protobuf wire integrity test**: Rewrite a real-structured `step_payload` containing nested messages and `antigravity-cli/brain/<old_cid>` paths (4-byte length change), then re-parse every field and assert exact field numbers, wire types, lengths, and rewritten paths.
5. **WAL-safe copy test**: Create a WAL-mode SQLite DB with uncommitted WAL frames (holding a reader/writer open), run `backup_and_transform_conv_db()`, and assert all WAL-only steps are present and `PRAGMA integrity_check == 'ok'`.
6. **Live read-only smoke test**: `agy-sync status`, `agy-sync projects`, and `agy-sync plan --direction both` can be run safely against the real `~/.gemini/` directory in read-only mode to verify parsing against real data.
