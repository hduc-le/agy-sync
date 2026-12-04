"""Deterministic UUID5 mapping, anti-loop lineage ledger, and change classification."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from agy_sync.models import ActionKind, Direction, SessionSummary, SessionTree, StoreKind
from agy_sync.sqlite_io import atomic_write_text

LEDGER_VERSION = 1


def map_cid(cid: str, direction: Direction) -> str:
    """Deterministically map a conversation UUID for the given single sync direction.

    CLI -> Desktop matches agy-session-migrator's UUID5 namespace/prefix so existing
    migrated sessions are recognized automatically.
    """
    if direction is Direction.CLI_TO_DESKTOP:
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"antigravity-desktop:{cid}"))
    if direction is Direction.DESKTOP_TO_CLI:
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"antigravity-cli:{cid}"))
    raise ValueError(f"map_cid requires a single direction, got {direction!r}")


@dataclass(frozen=True)
class LedgerRecord:
    """Recorded lineage between an origin session and its synced mirror."""

    origin_store: str
    origin_cid: str
    mirror_store: str
    mirror_cid: str
    tree_root_origin_cid: str
    target_project_id: str
    source_step_count: int
    source_last_modified_time: str
    source_mtime_ns: int
    mirror_step_count: int
    mirror_last_modified_time: str
    synced_at: str

    @property
    def key(self) -> str:
        return f"{self.origin_store}:{self.origin_cid}"


class SyncLedger:
    """Persistent anti-loop and divergence tracking ledger stored at state.json."""

    def __init__(self, records: Mapping[str, LedgerRecord] | None = None) -> None:
        self._records: dict[str, LedgerRecord] = dict(records or {})
        self._by_mirror: dict[tuple[str, str], LedgerRecord] = {
            (r.mirror_store, r.mirror_cid): r for r in self._records.values()
        }

    @classmethod
    def load(cls, path: Path) -> SyncLedger:
        """Read-only load of state.json; returns an empty ledger if absent or unreadable."""
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        raw_records = raw.get("records")
        if not isinstance(raw_records, dict):
            return cls()

        records: dict[str, LedgerRecord] = {}
        for key, val in raw_records.items():
            if not isinstance(val, dict):
                continue
            try:
                rec = LedgerRecord(
                    origin_store=str(val["origin_store"]),
                    origin_cid=str(val["origin_cid"]),
                    mirror_store=str(val["mirror_store"]),
                    mirror_cid=str(val["mirror_cid"]),
                    tree_root_origin_cid=str(val.get("tree_root_origin_cid") or val["origin_cid"]),
                    target_project_id=str(val.get("target_project_id") or ""),
                    source_step_count=int(val.get("source_step_count") or 0),
                    source_last_modified_time=str(val.get("source_last_modified_time") or ""),
                    source_mtime_ns=int(val.get("source_mtime_ns") or 0),
                    mirror_step_count=int(val.get("mirror_step_count") or 0),
                    mirror_last_modified_time=str(val.get("mirror_last_modified_time") or ""),
                    synced_at=str(val.get("synced_at") or ""),
                )
            except (KeyError, TypeError, ValueError):
                continue
            records[str(key)] = rec
        return cls(records)

    def get_by_origin(self, origin_store: StoreKind, origin_cid: str) -> LedgerRecord | None:
        return self._records.get(f"{origin_store.value}:{origin_cid}")

    def get_by_mirror(self, mirror_store: StoreKind, mirror_cid: str) -> LedgerRecord | None:
        return self._by_mirror.get((mirror_store.value, mirror_cid))

    def record_sync(
        self,
        *,
        origin: SessionSummary,
        mirror_store: StoreKind,
        mirror_cid: str,
        tree_root_origin_cid: str,
        target_project_id: str,
    ) -> LedgerRecord:
        rec = LedgerRecord(
            origin_store=origin.store.value,
            origin_cid=origin.session_id,
            mirror_store=mirror_store.value,
            mirror_cid=mirror_cid,
            tree_root_origin_cid=tree_root_origin_cid,
            target_project_id=target_project_id,
            source_step_count=origin.step_count,
            source_last_modified_time=origin.last_modified_time,
            source_mtime_ns=origin.db_mtime_ns,
            mirror_step_count=origin.step_count,
            mirror_last_modified_time=origin.last_modified_time,
            synced_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self._records[rec.key] = rec
        self._by_mirror[(rec.mirror_store, rec.mirror_cid)] = rec
        return rec

    @property
    def record_count(self) -> int:
        return len(self._records)

    def save(self, path: Path) -> int:
        payload = {
            "version": LEDGER_VERSION,
            "records": {k: asdict(v) for k, v in sorted(self._records.items())},
        }
        return atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def build_reverse_mirror_map(dst_cids: Iterable[str], direction: Direction) -> dict[str, str]:
    """Build {expected_src_mirror_cid: dst_origin_cid} for stateless anti-loop detection."""
    rev = direction.reversed
    return {map_cid(dst_cid, rev): dst_cid for dst_cid in dst_cids}


def _node_is_newer(src: SessionSummary, dst: SessionSummary) -> bool:
    if src.step_count > dst.step_count:
        return True
    return src.last_modified_ms > dst.last_modified_ms


def classify_tree(
    tree: SessionTree,
    direction: Direction,
    *,
    dst_sessions: Mapping[str, SessionSummary],
    reverse_mirrors: Mapping[str, str],
    ledger: SyncLedger,
    force: bool = False,
) -> tuple[ActionKind, str, tuple[str, ...]]:
    """Classify a candidate source root SessionTree for syncing in a single direction."""
    root = tree.root
    src_store = direction.source_store
    dst_store = direction.target_store
    warnings: list[str] = []

    ledger_mirror = ledger.get_by_mirror(src_store, root.session_id)
    if ledger_mirror is not None:
        if root.step_count > ledger_mirror.mirror_step_count:
            warnings.append(
                f"mirror {root.session_id} has {root.step_count} steps vs recorded "
                f"{ledger_mirror.mirror_step_count}; edit origin {ledger_mirror.origin_store}:"
                f"{ledger_mirror.origin_cid} instead"
            )
        origin_ref = f"{ledger_mirror.origin_store}:{ledger_mirror.origin_cid}"
        return (
            ActionKind.SKIP,
            f"mirror_skip: synced mirror of {origin_ref}",
            tuple(warnings),
        )

    stateless_origin = reverse_mirrors.get(root.session_id)
    if stateless_origin is not None:
        return (
            ActionKind.SKIP,
            f"mirror_skip: reverse-mapped mirror of {dst_store.value}:{stateless_origin}",
            (),
        )

    dst_cid = map_cid(root.session_id, direction)
    existing_dst = dst_sessions.get(dst_cid)
    if existing_dst is None:
        return ActionKind.CREATE, "new session", ()

    origin_rec = ledger.get_by_origin(src_store, root.session_id)
    source_changed = _node_is_newer(root, existing_dst)
    if not source_changed:
        for desc in tree.descendants:
            desc_dst_cid = map_cid(desc.session_id, direction)
            desc_dst = dst_sessions.get(desc_dst_cid)
            if desc_dst is None or _node_is_newer(desc, desc_dst):
                source_changed = True
                break

    if origin_rec is not None:
        dst_diverged = existing_dst.step_count > origin_rec.mirror_step_count or (
            bool(existing_dst.last_modified_time)
            and bool(origin_rec.mirror_last_modified_time)
            and existing_dst.last_modified_time > origin_rec.mirror_last_modified_time
        )
        src_changed_since_sync = (
            root.step_count > origin_rec.source_step_count
            or (
                bool(root.last_modified_time)
                and bool(origin_rec.source_last_modified_time)
                and root.last_modified_time > origin_rec.source_last_modified_time
            )
            or source_changed
        )
        if dst_diverged and src_changed_since_sync:
            if force:
                return (
                    ActionKind.UPDATE,
                    "forced overwrite of diverged target mirror",
                    ("target mirror had independent edits; overwriting due to --force",),
                )
            return (
                ActionKind.CONFLICT,
                "diverged: both origin and target mirror modified since last sync",
                ("re-run with --force to overwrite target mirror",),
            )

    if source_changed:
        return ActionKind.UPDATE, "source has newer steps, timestamp, or descendants", ()

    if force:
        return ActionKind.UPDATE, "forced re-sync", ()

    return ActionKind.UP_TO_DATE, "target mirror is up to date", ()


def build_tree_replacements(
    id_map: Mapping[str, str],
    src_dir: Path,
    dst_dir: Path,
) -> dict[bytes, bytes]:
    """Build ordered replacement pairs for recursive protobuf and pbtxt rewriting.

    Includes full POSIX paths, file:// URIs, relative store-dir/brain/<cid> paths,
    and bare 36-byte UUIDs. Never replaces bare store directory names outside /brain/<cid>.
    """
    src_posix = src_dir.as_posix().rstrip("/")
    dst_posix = dst_dir.as_posix().rstrip("/")
    src_name = src_dir.name
    dst_name = dst_dir.name

    replacements: dict[bytes, bytes] = {}
    for old_cid, new_cid in id_map.items():
        if not old_cid or old_cid == new_cid:
            continue
        pairs = [
            (f"file://{src_posix}/brain/{old_cid}", f"file://{dst_posix}/brain/{new_cid}"),
            (f"{src_posix}/brain/{old_cid}", f"{dst_posix}/brain/{new_cid}"),
            (f"{src_name}/brain/{old_cid}", f"{dst_name}/brain/{new_cid}"),
            (old_cid, new_cid),
        ]
        for old_s, new_s in pairs:
            if old_s != new_s:
                replacements[old_s.encode("utf-8")] = new_s.encode("utf-8")

    return replacements
