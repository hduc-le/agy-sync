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
    mirror_mtime_ns: int = 0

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
                    mirror_mtime_ns=int(val.get("mirror_mtime_ns") or 0),
                )
            except (KeyError, TypeError, ValueError):
                continue
            records[str(key)] = rec
        return cls(records)

    def get_by_origin(self, origin_store: StoreKind, origin_cid: str) -> LedgerRecord | None:
        return self._records.get(f"{origin_store.value}:{origin_cid}")

    def get_by_origin_key(self, origin_store_key: str, origin_cid: str) -> LedgerRecord | None:
        return self._records.get(f"{origin_store_key}:{origin_cid}")

    def get_by_mirror(self, mirror_store: StoreKind, mirror_cid: str) -> LedgerRecord | None:
        return self._by_mirror.get((mirror_store.value, mirror_cid))

    def record_import(
        self,
        *,
        origin_store_key: str,
        origin: SessionSummary,
        target_store: StoreKind,
        target_cid: str,
        tree_root_origin_cid: str,
        target_project_id: str,
        target_mtime_ns: int = 0,
    ) -> LedgerRecord:
        rec = LedgerRecord(
            origin_store=origin_store_key,
            origin_cid=origin.session_id,
            mirror_store=target_store.value,
            mirror_cid=target_cid,
            tree_root_origin_cid=tree_root_origin_cid,
            target_project_id=target_project_id,
            source_step_count=origin.step_count,
            source_last_modified_time=origin.last_modified_time,
            source_mtime_ns=origin.db_mtime_ns,
            mirror_step_count=origin.step_count,
            mirror_last_modified_time=origin.last_modified_time,
            synced_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            mirror_mtime_ns=target_mtime_ns,
        )
        self._records[rec.key] = rec
        self._by_mirror[(rec.mirror_store, rec.mirror_cid)] = rec
        return rec

    def record_sync(
        self,
        *,
        origin: SessionSummary,
        mirror_store: StoreKind,
        mirror_cid: str,
        tree_root_origin_cid: str,
        target_project_id: str,
        mirror_mtime_ns: int = 0,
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
            mirror_mtime_ns=mirror_mtime_ns,
        )
        self._records[rec.key] = rec
        self._by_mirror[(rec.mirror_store, rec.mirror_cid)] = rec
        return rec

    def record_back_sync(
        self,
        *,
        mirror: SessionSummary,
        origin_store: StoreKind,
        origin_cid: str,
        origin_mtime_ns: int,
        tree_root_origin_cid: str,
        target_project_id: str,
    ) -> LedgerRecord:
        """Update an existing origin<->mirror record in place after a back-sync.

        If no prior record exists (e.g. stateless forced back-sync after state.json was
        deleted), records the pair with the canonical origin->mirror orientation so future
        forward and back syncs stay consistent without reversed duplicates.
        """
        existing = self.get_by_mirror(mirror.store, mirror.session_id)
        if (
            existing is not None
            and existing.origin_store == origin_store.value
            and existing.origin_cid == origin_cid
        ):
            rec = LedgerRecord(
                origin_store=existing.origin_store,
                origin_cid=existing.origin_cid,
                mirror_store=existing.mirror_store,
                mirror_cid=existing.mirror_cid,
                tree_root_origin_cid=existing.tree_root_origin_cid,
                target_project_id=existing.target_project_id or target_project_id,
                source_step_count=mirror.step_count,
                source_last_modified_time=mirror.last_modified_time,
                source_mtime_ns=origin_mtime_ns,
                mirror_step_count=mirror.step_count,
                mirror_last_modified_time=mirror.last_modified_time,
                synced_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                mirror_mtime_ns=mirror.db_mtime_ns,
            )
        else:
            rec = LedgerRecord(
                origin_store=origin_store.value,
                origin_cid=origin_cid,
                mirror_store=mirror.store.value,
                mirror_cid=mirror.session_id,
                tree_root_origin_cid=tree_root_origin_cid,
                target_project_id=target_project_id,
                source_step_count=mirror.step_count,
                source_last_modified_time=mirror.last_modified_time,
                source_mtime_ns=origin_mtime_ns,
                mirror_step_count=mirror.step_count,
                mirror_last_modified_time=mirror.last_modified_time,
                synced_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                mirror_mtime_ns=mirror.db_mtime_ns,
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


def resolve_tree_id_map(
    tree: SessionTree,
    direction: Direction,
    *,
    reverse_mirrors: Mapping[str, str],
    ledger: SyncLedger,
) -> tuple[dict[str, str], bool]:
    """Resolve source->target UUID mapping for every node in a SessionTree.

    Returns (id_map, is_back_sync), where is_back_sync is True when tree.root is a known
    mirror of a target-store origin (via ledger or stateless reverse-map). Known mirror
    nodes always map back to their exact target-store UUID; brand-new nodes map via
    deterministic UUID5.
    """
    src_store = direction.source_store
    dst_store = direction.target_store
    root = tree.root

    root_mirror_rec = ledger.get_by_mirror(src_store, root.session_id)
    is_back_sync = (
        root_mirror_rec is not None and root_mirror_rec.origin_store == dst_store.value
    ) or root.session_id in reverse_mirrors

    id_map: dict[str, str] = {}
    for session in tree.all_sessions():
        cid = session.session_id
        mirror_rec = ledger.get_by_mirror(src_store, cid)
        if mirror_rec is not None and mirror_rec.origin_store == dst_store.value:
            id_map[cid] = mirror_rec.origin_cid
            continue
        origin_rec = ledger.get_by_origin(src_store, cid)
        if origin_rec is not None and origin_rec.mirror_store == dst_store.value:
            id_map[cid] = origin_rec.mirror_cid
            continue
        stateless_origin = reverse_mirrors.get(cid)
        if stateless_origin is not None:
            id_map[cid] = stateless_origin
            continue
        id_map[cid] = map_cid(cid, direction)

    return id_map, is_back_sync


def _parse_iso_dt(ts: str) -> datetime | None:
    text = ts.strip()
    if not text or text.startswith("0001"):
        return None
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_untouched_db_fallback(session: SessionSummary, recorded_mtime_ns: int) -> bool:
    return (
        bool(session.extra.get("from_db_fallback"))
        and recorded_mtime_ns > 0
        and session.db_mtime_ns == recorded_mtime_ns
    )


def _changed_since_watermark(
    session: SessionSummary,
    recorded_step_count: int,
    recorded_last_modified_time: str,
    recorded_mtime_ns: int = 0,
) -> bool:
    if _is_untouched_db_fallback(session, recorded_mtime_ns):
        return False
    if session.step_count > recorded_step_count:
        return True
    if session.last_modified_time and recorded_last_modified_time:
        cur_dt = _parse_iso_dt(session.last_modified_time)
        rec_dt = _parse_iso_dt(recorded_last_modified_time)
        if cur_dt is not None and rec_dt is not None:
            return cur_dt > rec_dt
        return session.last_modified_time > recorded_last_modified_time
    return False


def _node_is_newer(src: SessionSummary, dst: SessionSummary) -> bool:
    if src.step_count > dst.step_count:
        return True
    return src.last_modified_ms > dst.last_modified_ms


def _has_unmapped_dst_child(
    dst_sessions: Mapping[str, SessionSummary],
    mapped_dst_cids: set[str],
) -> bool:
    return any(
        dst_s.parent_conversation_id in mapped_dst_cids and dst_s.session_id not in mapped_dst_cids
        for dst_s in dst_sessions.values()
    )


def _classify_back_sync(
    tree: SessionTree,
    direction: Direction,
    *,
    dst_sessions: Mapping[str, SessionSummary],
    id_map: Mapping[str, str],
    ledger: SyncLedger,
    ledger_mirror: LedgerRecord | None,
    origin_cid: str,
    force: bool,
) -> tuple[ActionKind, str, tuple[str, ...]]:
    root = tree.root
    src_store = direction.source_store
    dst_store = direction.target_store
    existing_origin = dst_sessions.get(origin_cid)

    if existing_origin is None:
        return (
            ActionKind.CREATE,
            f"back-sync restore: mirror {src_store.value}:{root.session_id} -> "
            f"missing origin {dst_store.value}:{origin_cid}",
            (),
        )

    if ledger_mirror is not None and _is_untouched_db_fallback(root, ledger_mirror.mirror_mtime_ns):
        mirror_changed = False
    else:
        mirror_changed = _node_is_newer(root, existing_origin)
        if not mirror_changed and ledger_mirror is not None:
            mirror_changed = _changed_since_watermark(
                root,
                ledger_mirror.mirror_step_count,
                ledger_mirror.mirror_last_modified_time,
                ledger_mirror.mirror_mtime_ns,
            )

    if not mirror_changed:
        for desc in tree.descendants:
            desc_dst = dst_sessions.get(id_map[desc.session_id])
            if desc_dst is None:
                mirror_changed = True
                break
            desc_mirror_rec = ledger.get_by_mirror(src_store, desc.session_id)
            if desc_mirror_rec is not None and _is_untouched_db_fallback(
                desc, desc_mirror_rec.mirror_mtime_ns
            ):
                continue
            if _node_is_newer(desc, desc_dst):
                mirror_changed = True
                break
            if desc_mirror_rec is not None and _changed_since_watermark(
                desc,
                desc_mirror_rec.mirror_step_count,
                desc_mirror_rec.mirror_last_modified_time,
                desc_mirror_rec.mirror_mtime_ns,
            ):
                mirror_changed = True
                break
            desc_origin_rec = ledger.get_by_origin(src_store, desc.session_id)
            if desc_origin_rec is not None and _changed_since_watermark(
                desc,
                desc_origin_rec.source_step_count,
                desc_origin_rec.source_last_modified_time,
                desc_origin_rec.source_mtime_ns,
            ):
                mirror_changed = True
                break

    if ledger_mirror is None:
        if not mirror_changed:
            if force:
                return (
                    ActionKind.UPDATE,
                    f"forced stateless back-sync: mirror {src_store.value}:{root.session_id} -> "
                    f"origin {dst_store.value}:{origin_cid}",
                    (
                        "no ledger watermark exists to prove origin is untouched; "
                        "overwriting due to --force",
                    ),
                )
            return (
                ActionKind.UP_TO_DATE,
                f"back-sync up to date: reverse-mapped mirror of {dst_store.value}:{origin_cid}",
                (),
            )
        if force:
            return (
                ActionKind.UPDATE,
                f"forced stateless back-sync: mirror {src_store.value}:{root.session_id} -> "
                f"origin {dst_store.value}:{origin_cid}",
                (
                    "no ledger watermark exists to prove origin is untouched; "
                    "overwriting due to --force",
                ),
            )
        return (
            ActionKind.CONFLICT,
            f"back-sync blocked: no ledger watermark to prove origin "
            f"{dst_store.value}:{origin_cid} is untouched",
            ("state.json has no watermark for this pair; re-run with --force to overwrite origin",),
        )

    origin_changed = _changed_since_watermark(
        existing_origin,
        ledger_mirror.source_step_count,
        ledger_mirror.source_last_modified_time,
        ledger_mirror.source_mtime_ns,
    )
    if not origin_changed:
        for desc in tree.descendants:
            desc_dst = dst_sessions.get(id_map[desc.session_id])
            if desc_dst is None:
                continue
            desc_mirror_rec = ledger.get_by_mirror(src_store, desc.session_id)
            if desc_mirror_rec is not None and _changed_since_watermark(
                desc_dst,
                desc_mirror_rec.source_step_count,
                desc_mirror_rec.source_last_modified_time,
                desc_mirror_rec.source_mtime_ns,
            ):
                origin_changed = True
                break
            desc_origin_rec = ledger.get_by_origin(src_store, desc.session_id)
            if desc_origin_rec is not None and _changed_since_watermark(
                desc_dst,
                desc_origin_rec.mirror_step_count,
                desc_origin_rec.mirror_last_modified_time,
                desc_origin_rec.mirror_mtime_ns,
            ):
                origin_changed = True
                break
    if not origin_changed and _has_unmapped_dst_child(dst_sessions, set(id_map.values())):
        origin_changed = True

    if not mirror_changed:
        if force:
            if origin_changed:
                return (
                    ActionKind.UPDATE,
                    f"forced back-sync overwrite of modified origin {dst_store.value}:{origin_cid}",
                    ("origin had independent edits; overwriting due to --force",),
                )
            return (
                ActionKind.UPDATE,
                f"forced back-sync: mirror {src_store.value}:{root.session_id} -> "
                f"origin {dst_store.value}:{origin_cid}",
                (),
            )
        return (
            ActionKind.UP_TO_DATE,
            f"back-sync up to date: mirror of {dst_store.value}:{origin_cid}",
            (),
        )

    if not origin_changed:
        return (
            ActionKind.UPDATE,
            f"back-sync fast-forward: mirror {src_store.value}:{root.session_id} -> "
            f"origin {dst_store.value}:{origin_cid}",
            (),
        )

    if force:
        return (
            ActionKind.UPDATE,
            f"forced back-sync overwrite of diverged origin {dst_store.value}:{origin_cid}",
            ("both origin and mirror have independent edits; overwriting origin due to --force",),
        )
    return (
        ActionKind.CONFLICT,
        f"diverged: both origin {dst_store.value}:{origin_cid} and mirror "
        f"{src_store.value}:{root.session_id} modified since last sync",
        ("re-run with --force to overwrite origin with mirror",),
    )


def classify_tree(
    tree: SessionTree,
    direction: Direction,
    *,
    dst_sessions: Mapping[str, SessionSummary],
    reverse_mirrors: Mapping[str, str],
    ledger: SyncLedger,
    id_map: Mapping[str, str] | None = None,
    force: bool = False,
) -> tuple[ActionKind, str, tuple[str, ...]]:
    """Classify a candidate source root SessionTree for syncing in a single direction."""
    root = tree.root
    src_store = direction.source_store
    dst_store = direction.target_store

    if id_map is None:
        resolved_map, is_back_sync = resolve_tree_id_map(
            tree,
            direction,
            reverse_mirrors=reverse_mirrors,
            ledger=ledger,
        )
    else:
        resolved_map = id_map
        root_mirror_rec = ledger.get_by_mirror(src_store, root.session_id)
        is_back_sync = (
            root_mirror_rec is not None and root_mirror_rec.origin_store == dst_store.value
        ) or root.session_id in reverse_mirrors

    if is_back_sync:
        ledger_mirror = ledger.get_by_mirror(src_store, root.session_id)
        if ledger_mirror is not None and ledger_mirror.origin_store != dst_store.value:
            ledger_mirror = None
        origin_cid = resolved_map[root.session_id]
        return _classify_back_sync(
            tree,
            direction,
            dst_sessions=dst_sessions,
            id_map=resolved_map,
            ledger=ledger,
            ledger_mirror=ledger_mirror,
            origin_cid=origin_cid,
            force=force,
        )

    dst_cid = resolved_map[root.session_id]
    existing_dst = dst_sessions.get(dst_cid)
    if existing_dst is None:
        return ActionKind.CREATE, "new session", ()

    origin_rec = ledger.get_by_origin(src_store, root.session_id)
    source_changed = _node_is_newer(root, existing_dst)
    if not source_changed:
        for desc in tree.descendants:
            desc_dst = dst_sessions.get(resolved_map[desc.session_id])
            if desc_dst is None or _node_is_newer(desc, desc_dst):
                source_changed = True
                break

    if origin_rec is not None:
        dst_diverged = _changed_since_watermark(
            existing_dst,
            origin_rec.mirror_step_count,
            origin_rec.mirror_last_modified_time,
            origin_rec.mirror_mtime_ns,
        )
        if not dst_diverged:
            for desc in tree.descendants:
                desc_dst = dst_sessions.get(resolved_map[desc.session_id])
                if desc_dst is None:
                    continue
                desc_origin_rec = ledger.get_by_origin(src_store, desc.session_id)
                if desc_origin_rec is not None and _changed_since_watermark(
                    desc_dst,
                    desc_origin_rec.mirror_step_count,
                    desc_origin_rec.mirror_last_modified_time,
                    desc_origin_rec.mirror_mtime_ns,
                ):
                    dst_diverged = True
                    break
                desc_mirror_rec = ledger.get_by_mirror(src_store, desc.session_id)
                if desc_mirror_rec is not None and _changed_since_watermark(
                    desc_dst,
                    desc_mirror_rec.source_step_count,
                    desc_mirror_rec.source_last_modified_time,
                    desc_mirror_rec.source_mtime_ns,
                ):
                    dst_diverged = True
                    break
        if not dst_diverged and _has_unmapped_dst_child(dst_sessions, set(resolved_map.values())):
            dst_diverged = True

        src_changed_since_sync = (
            _changed_since_watermark(
                root,
                origin_rec.source_step_count,
                origin_rec.source_last_modified_time,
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
