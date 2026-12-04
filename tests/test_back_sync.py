"""Comprehensive tests for symmetric fast-forward back-sync, ping-pong, and pre-write backups."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from agy_sync.mapper import SyncLedger, _changed_since_watermark, map_cid
from agy_sync.models import ActionKind, Direction, SessionSummary, StoreKind, StorePaths
from agy_sync.protobuf import WIRE_LEN, WireField, encode_fields, parse_fields
from agy_sync.sqlite_io import check_integrity, readonly_connection
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
from tests.conftest import (
    create_conv_db,
    insert_summary_row,
    make_raw_summary_blob,
    make_trajectory_metadata_blob,
    write_project_json,
)


def _seed_cli_origin(
    paths: StorePaths,
    *,
    root_cid: str = "20000000-0000-4000-8000-000000000001",
    child_cid: str | None = None,
) -> tuple[str, str | None]:
    write_project_json(
        paths.config_dir,
        "proj-myapp.json",
        {
            "id": "proj-myapp-id",
            "name": "MyApp",
            "projectResources": {
                "resources": [{"gitFolder": {"folderUri": "file:///work/myapp"}}]
            },
        },
    )
    root_meta = make_trajectory_metadata_blob(
        root_cid=root_cid,
        project_id="default-cli-project",
        workspace_uris=("file:///work/myapp",),
    )
    root_brain_ref = f"antigravity-cli/brain/{root_cid}/notes.md"
    step_payload = encode_fields(
        [WireField(1, WIRE_LEN, root_brain_ref.encode("utf-8"))]
    )
    create_conv_db(
        paths.cli_dir,
        cid=root_cid,
        trajectory_id=f"traj-{root_cid[:8]}",
        source_int=17,
        meta_blob=root_meta,
        steps=[(0, 1, 3, None, step_payload, 0), (1, 2, 3, None, step_payload, 0)],
    )
    insert_summary_row(
        paths.cli_dir,
        cid=root_cid,
        title="Ping Pong Session",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///work/myapp"],
        step_count=2,
        last_modified_time="2026-12-03 17:00:00.000000+00:00",
        raw_summary=make_raw_summary_blob(
            title="Ping Pong Session",
            step_count=2,
            trajectory_id=f"traj-{root_cid[:8]}",
            meta_blob=root_meta,
            source_enum=17,
        ),
    )

    if child_cid is not None:
        child_meta = make_trajectory_metadata_blob(
            root_cid=root_cid,
            parent_cid=root_cid,
            project_id="default-cli-project",
            nesting_depth=1,
        )
        create_conv_db(
            paths.cli_dir,
            cid=child_cid,
            trajectory_id=f"traj-{child_cid[:8]}",
            source_int=17,
            meta_blob=child_meta,
            steps=[(0, 1, 3, None, step_payload, 0)],
        )
        insert_summary_row(
            paths.cli_dir,
            cid=child_cid,
            title="Existing Subagent S1",
            store=StoreKind.CLI,
            project_id="default-cli-project",
            workspace_uris=["file:///work/myapp"],
            step_count=1,
            last_modified_time="2026-12-03 17:00:00.000000+00:00",
            parent_conversation_id=root_cid,
            nesting_depth=1,
            agent_name="researcher",
            raw_summary=make_raw_summary_blob(
                title="Existing Subagent S1",
                step_count=1,
                trajectory_id=f"traj-{child_cid[:8]}",
                meta_blob=child_meta,
                source_enum=17,
            ),
        )

    return root_cid, child_cid


def _bump_session(
    store_dir: Path,
    cid: str,
    *,
    step_count: int,
    last_modified_time: str,
    new_step_payload: bytes | None = None,
) -> None:
    if new_step_payload is not None:
        conv_db = store_dir / "conversations" / f"{cid}.db"
        with sqlite3.connect(str(conv_db)) as conn:
            max_idx = conn.execute("SELECT COALESCE(MAX(idx), -1) FROM steps").fetchone()[0]
            conn.execute(
                "INSERT INTO steps (idx, step_type, status, step_payload, step_format) "
                "VALUES (?, 1, 3, ?, 0)",
                (int(max_idx) + 1, new_step_payload),
            )
            conn.commit()
    with sqlite3.connect(str(store_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = ?, last_modified_time = ? "
            "WHERE conversation_id = ?",
            (step_count, last_modified_time, cid),
        )
        conn.commit()


def test_ping_pong_uuid_mapping_and_anti_loop(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cid_a, _ = _seed_cli_origin(paths)
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)
    cid_a_double_prime = map_cid(cid_a_prime, Direction.DESKTOP_TO_CLI)

    plan_fwd = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_fwd.create_count == 1
    assert execute_sync_plan(plan_fwd, dry_run=False).succeeded is True

    desktop_brain_ref = f"antigravity/brain/{cid_a_prime}/reply.md"
    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=5,
        last_modified_time="2026-12-03 18:00:00.000000+00:00",
        new_step_payload=encode_fields([WireField(1, WIRE_LEN, desktop_brain_ref.encode("utf-8"))]),
    )

    plan_back = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_back.update_count == 1
    assert plan_back.create_count == 0
    action_back = plan_back.actions[0]
    assert action_back.is_back_sync is True
    assert action_back.source_session_id == cid_a_prime
    assert action_back.target_session_id == cid_a
    assert "back-sync fast-forward" in action_back.reason

    res_back = execute_sync_plan(plan_back, dry_run=False)
    assert res_back.succeeded is True
    assert res_back.applied_count == 1

    assert not (paths.cli_dir / "conversations" / f"{cid_a_double_prime}.db").exists()
    assert check_integrity(paths.cli_dir / "conversations" / f"{cid_a}.db") == (True, "ok")

    with readonly_connection(paths.cli_dir / "conversations" / f"{cid_a}.db") as conn:
        last_payload = conn.execute(
            "SELECT step_payload FROM steps ORDER BY idx DESC LIMIT 1"
        ).fetchone()[0]
        fields = parse_fields(bytes(last_payload))
        assert fields[0].value == f"antigravity-cli/brain/{cid_a}/reply.md".encode()

    ledger = SyncLedger.load(paths.resolved_state_file())
    assert ledger.record_count == 1
    rec = ledger.get_by_origin(StoreKind.CLI, cid_a)
    assert rec is not None
    assert rec.mirror_cid == cid_a_prime
    assert rec.source_step_count == 5
    assert rec.mirror_step_count == 5

    plan_idle = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan_idle.create_count == 0
    assert plan_idle.update_count == 0
    assert plan_idle.conflict_count == 0
    assert plan_idle.up_to_date_count == 2

    _bump_session(
        paths.cli_dir,
        cid_a,
        step_count=8,
        last_modified_time="2026-12-03 19:00:00.000000+00:00",
    )
    plan_fwd2 = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_fwd2.update_count == 1
    assert plan_fwd2.actions[0].is_back_sync is False
    assert plan_fwd2.actions[0].target_session_id == cid_a_prime
    assert execute_sync_plan(plan_fwd2, dry_run=False).succeeded is True

    with readonly_connection(paths.app_dir / "conversation_summaries.db") as conn:
        steps = conn.execute(
            "SELECT step_count FROM conversation_summaries WHERE conversation_id = ?",
            (cid_a_prime,),
        ).fetchone()[0]
        assert steps == 8
    assert not (paths.cli_dir / "conversations" / f"{cid_a_double_prime}.db").exists()


def test_back_sync_subagents_existing_and_brand_new_round_trip(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    cid_a, cid_s1 = _seed_cli_origin(
        paths,
        child_cid="20000000-0000-4000-8000-000000000002",
    )
    assert cid_s1 is not None
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)
    cid_s1_prime = map_cid(cid_s1, Direction.CLI_TO_DESKTOP)

    plan_fwd = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert execute_sync_plan(plan_fwd, dry_run=False).succeeded is True

    _bump_session(
        paths.app_dir,
        cid_s1_prime,
        step_count=3,
        last_modified_time="2026-12-03 18:00:00.000000+00:00",
    )

    cid_s2 = "30000000-0000-4000-8000-000000000099"
    cid_s2_prime = map_cid(cid_s2, Direction.DESKTOP_TO_CLI)
    cid_s2_double_prime = map_cid(cid_s2_prime, Direction.CLI_TO_DESKTOP)
    s2_meta = make_trajectory_metadata_blob(
        root_cid=cid_a_prime,
        parent_cid=cid_a_prime,
        project_id="proj-myapp-id",
        nesting_depth=1,
    )
    create_conv_db(
        paths.app_dir,
        cid=cid_s2,
        trajectory_id="traj-s2-new",
        source_int=12,
        meta_blob=s2_meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=cid_s2,
        title="Brand New Desktop Subagent S2",
        store=StoreKind.DESKTOP,
        project_id="proj-myapp-id",
        workspace_uris=["file:///work/myapp"],
        step_count=1,
        last_modified_time="2026-12-03 18:05:00.000000+00:00",
        parent_conversation_id=cid_a_prime,
        nesting_depth=1,
        agent_name="verifier",
        raw_summary=make_raw_summary_blob(
            title="Brand New Desktop Subagent S2",
            step_count=1,
            trajectory_id="traj-s2-new",
            meta_blob=s2_meta,
            source_enum=12,
        ),
    )

    plan_back = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_back.update_count == 1
    back_action = plan_back.actions[0]
    assert back_action.is_back_sync is True
    assert back_action.id_map[cid_a_prime] == cid_a
    assert back_action.id_map[cid_s1_prime] == cid_s1
    assert back_action.id_map[cid_s2] == cid_s2_prime
    assert execute_sync_plan(plan_back, dry_run=False).succeeded is True

    with readonly_connection(paths.cli_dir / "conversation_summaries.db") as conn:
        s1_steps = conn.execute(
            "SELECT step_count FROM conversation_summaries WHERE conversation_id = ?",
            (cid_s1,),
        ).fetchone()[0]
        assert s1_steps == 3
        s2_row = conn.execute(
            "SELECT parent_conversation_id, step_count FROM conversation_summaries "
            "WHERE conversation_id = ?",
            (cid_s2_prime,),
        ).fetchone()
        assert tuple(s2_row) == (cid_a, 1)

    _bump_session(
        paths.cli_dir,
        cid_s2_prime,
        step_count=4,
        last_modified_time="2026-12-03 19:00:00.000000+00:00",
    )

    plan_roundtrip = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_roundtrip.update_count == 1
    rt_action = plan_roundtrip.actions[0]
    assert rt_action.is_back_sync is False
    assert rt_action.id_map[cid_a] == cid_a_prime
    assert rt_action.id_map[cid_s1] == cid_s1_prime
    assert rt_action.id_map[cid_s2_prime] == cid_s2
    assert execute_sync_plan(plan_roundtrip, dry_run=False).succeeded is True

    assert not (paths.app_dir / "conversations" / f"{cid_s2_double_prime}.db").exists()
    desktop_dbs = sorted(p.stem for p in (paths.app_dir / "conversations").glob("*.db"))
    assert desktop_dbs == sorted([cid_a_prime, cid_s1_prime, cid_s2])
    with readonly_connection(paths.app_dir / "conversation_summaries.db") as conn:
        s2_steps = conn.execute(
            "SELECT step_count FROM conversation_summaries WHERE conversation_id = ?",
            (cid_s2,),
        ).fetchone()[0]
        assert s2_steps == 4


def test_back_sync_watermark_conflicts_root_descendant_and_unmapped_child(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    cid_a, cid_s1 = _seed_cli_origin(
        paths,
        child_cid="20000000-0000-4000-8000-000000000012",
    )
    assert cid_s1 is not None
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)

    assert execute_sync_plan(
        build_sync_plan(paths, Direction.CLI_TO_DESKTOP), dry_run=False
    ).succeeded

    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=4,
        last_modified_time="2026-12-03 18:00:00.000000+00:00",
    )
    _bump_session(
        paths.cli_dir,
        cid_s1,
        step_count=3,
        last_modified_time="2026-12-03 18:05:00.000000+00:00",
    )

    plan_desc_conflict = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_desc_conflict.conflict_count == 1
    assert plan_desc_conflict.actions[0].is_back_sync is True

    plan_forced = build_sync_plan(paths, Direction.DESKTOP_TO_CLI, force=True)
    assert plan_forced.update_count == 1
    assert plan_forced.actions[0].warnings
    assert execute_sync_plan(plan_forced, dry_run=False).succeeded is True

    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=6,
        last_modified_time="2026-12-03 19:00:00.000000+00:00",
    )
    unmapped_child = "20000000-0000-4000-8000-000000000099"
    u_meta = make_trajectory_metadata_blob(
        root_cid=cid_a,
        parent_cid=cid_a,
        project_id="default-cli-project",
        nesting_depth=1,
    )
    create_conv_db(
        paths.cli_dir,
        cid=unmapped_child,
        trajectory_id="traj-unmapped",
        source_int=17,
        meta_blob=u_meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.cli_dir,
        cid=unmapped_child,
        title="Unmapped Origin Child",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///work/myapp"],
        step_count=1,
        last_modified_time="2026-12-03 19:05:00.000000+00:00",
        parent_conversation_id=cid_a,
        nesting_depth=1,
        raw_summary=make_raw_summary_blob(
            title="Unmapped Origin Child",
            step_count=1,
            trajectory_id="traj-unmapped",
            meta_blob=u_meta,
            source_enum=17,
        ),
    )

    plan_unmapped_conflict = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_unmapped_conflict.conflict_count == 1
    assert plan_unmapped_conflict.actions[0].is_back_sync is True


def test_back_sync_stateless_safety_without_state_json(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cid_a, _ = _seed_cli_origin(paths)
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)

    assert execute_sync_plan(
        build_sync_plan(paths, Direction.CLI_TO_DESKTOP), dry_run=False
    ).succeeded

    state_file = paths.resolved_state_file()
    assert state_file.is_file()
    state_file.unlink()

    plan_unchanged = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_unchanged.up_to_date_count == 1
    assert plan_unchanged.conflict_count == 0
    assert plan_unchanged.actions[0].is_back_sync is True

    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=6,
        last_modified_time="2026-12-03 18:30:00.000000+00:00",
    )

    plan_blocked = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_blocked.conflict_count == 1
    assert plan_blocked.actions[0].is_back_sync is True
    assert "no ledger watermark" in plan_blocked.actions[0].reason

    plan_force = build_sync_plan(paths, Direction.DESKTOP_TO_CLI, force=True)
    assert plan_force.update_count == 1
    assert plan_force.actions[0].is_back_sync is True
    assert plan_force.actions[0].target_session_id == cid_a
    assert plan_force.actions[0].warnings
    assert execute_sync_plan(plan_force, dry_run=False).succeeded is True

    ledger = SyncLedger.load(state_file)
    assert ledger.record_count == 1
    rec = ledger.get_by_origin(StoreKind.CLI, cid_a)
    assert rec is not None
    assert rec.mirror_cid == cid_a_prime
    assert rec.source_step_count == 6


def test_back_sync_preserves_desktop_project_and_folder_uri(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    write_project_json(
        paths.config_dir,
        "proj-secret.json",
        {
            "id": "proj-secret-id",
            "name": "SecretApp",
            "projectResources": {
                "resources": [{"folderUri": "file:///work/secret-app"}]
            },
        },
    )
    write_project_json(
        paths.config_dir,
        "proj-other.json",
        {
            "id": "proj-other-id",
            "name": "OtherApp",
            "projectResources": {
                "resources": [{"folderUri": "file:///work/other-app"}]
            },
        },
    )

    desk_cid = "40000000-0000-4000-8000-000000000001"
    cli_mirror_cid = map_cid(desk_cid, Direction.DESKTOP_TO_CLI)
    desk_meta = make_trajectory_metadata_blob(
        root_cid=desk_cid,
        project_id="proj-secret-id",
        workspace_uris=("file:///work/secret-app",),
    )
    create_conv_db(
        paths.app_dir,
        cid=desk_cid,
        trajectory_id="traj-desk-secret",
        source_int=12,
        meta_blob=desk_meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=desk_cid,
        title="Desktop Secret Session",
        store=StoreKind.DESKTOP,
        project_id="proj-secret-id",
        workspace_uris=["file:///work/secret-app"],
        step_count=1,
        last_modified_time="2026-12-03 17:00:00.000000+00:00",
        raw_summary=make_raw_summary_blob(
            title="Desktop Secret Session",
            step_count=1,
            trajectory_id="traj-desk-secret",
            meta_blob=desk_meta,
            source_enum=12,
        ),
    )

    assert execute_sync_plan(
        build_sync_plan(paths, Direction.DESKTOP_TO_CLI), dry_run=False
    ).succeeded

    with sqlite3.connect(str(paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 4, "
            "last_modified_time = '2026-12-03 18:00:00.000000+00:00', "
            "workspace_uris = '[\"file:///unrelated/tmp\"]' "
            "WHERE conversation_id = ?",
            (cli_mirror_cid,),
        )
        conn.commit()

    plan_back = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_back.update_count == 1
    action = plan_back.actions[0]
    assert action.is_back_sync is True
    assert action.target_session_id == desk_cid
    assert action.target_project_id == "proj-secret-id"
    assert action.target_project_name == "SecretApp"
    assert action.target_folder_uri == "file:///work/secret-app"

    assert execute_sync_plan(plan_back, dry_run=False).succeeded is True
    with readonly_connection(paths.app_dir / "conversation_summaries.db") as conn:
        row = conn.execute(
            "SELECT project_id, workspace_uris, step_count FROM conversation_summaries "
            "WHERE conversation_id = ?",
            (desk_cid,),
        ).fetchone()
        assert row["project_id"] == "proj-secret-id"
        assert "file:///work/secret-app" in row["workspace_uris"]
        assert row["step_count"] == 4

    plan_override = build_sync_plan(
        paths, Direction.CLI_TO_DESKTOP, project_override="OtherApp", force=True
    )
    assert plan_override.actions[0].target_project_id == "proj-other-id"


def test_bidirectional_direction_both_coordination(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cid_a, _ = _seed_cli_origin(paths)
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)

    assert execute_sync_plan(
        build_sync_plan(paths, Direction.BIDIRECTIONAL), dry_run=False
    ).succeeded

    _bump_session(
        paths.cli_dir,
        cid_a,
        step_count=4,
        last_modified_time="2026-12-03 18:00:00.000000+00:00",
    )
    plan_origin_newer = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan_origin_newer.update_count == 1
    assert plan_origin_newer.conflict_count == 0
    c2d = [a for a in plan_origin_newer.actions if a.direction is Direction.CLI_TO_DESKTOP][0]
    d2c = [a for a in plan_origin_newer.actions if a.direction is Direction.DESKTOP_TO_CLI][0]
    assert c2d.kind is ActionKind.UPDATE
    assert d2c.kind is ActionKind.SKIP
    assert execute_sync_plan(plan_origin_newer, dry_run=False).applied_count == 1

    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=7,
        last_modified_time="2026-12-03 19:00:00.000000+00:00",
    )
    plan_mirror_newer = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan_mirror_newer.update_count == 1
    assert plan_mirror_newer.conflict_count == 0
    c2d2 = [a for a in plan_mirror_newer.actions if a.direction is Direction.CLI_TO_DESKTOP][0]
    d2c2 = [a for a in plan_mirror_newer.actions if a.direction is Direction.DESKTOP_TO_CLI][0]
    assert c2d2.kind is ActionKind.UP_TO_DATE
    assert d2c2.kind is ActionKind.UPDATE
    assert d2c2.is_back_sync is True
    assert d2c2.target_session_id == cid_a
    assert execute_sync_plan(plan_mirror_newer, dry_run=False).applied_count == 1

    _bump_session(
        paths.cli_dir,
        cid_a,
        step_count=9,
        last_modified_time="2026-12-03 20:00:00.000000+00:00",
    )
    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=10,
        last_modified_time="2026-12-03 20:05:00.000000+00:00",
    )
    plan_both_changed = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan_both_changed.update_count == 0
    assert plan_both_changed.conflict_count == 1
    c2d3 = [a for a in plan_both_changed.actions if a.direction is Direction.CLI_TO_DESKTOP][0]
    d2c3 = [a for a in plan_both_changed.actions if a.direction is Direction.DESKTOP_TO_CLI][0]
    assert c2d3.kind is ActionKind.CONFLICT
    assert d2c3.kind is ActionKind.SKIP


def test_per_conversation_db_prewrite_backup_on_update(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    cid_a, _ = _seed_cli_origin(paths)
    cid_a_prime = map_cid(cid_a, Direction.CLI_TO_DESKTOP)

    assert execute_sync_plan(
        build_sync_plan(paths, Direction.CLI_TO_DESKTOP), dry_run=False, backup=True
    ).succeeded

    backup_root = paths.resolved_backup_dir()
    assert not list(backup_root.glob("*/desktop/conversations/*.db"))

    _bump_session(
        paths.cli_dir,
        cid_a,
        step_count=3,
        last_modified_time="2026-12-03 18:00:00.000000+00:00",
        new_step_payload=encode_fields([WireField(1, WIRE_LEN, b"forward-update-step")]),
    )
    assert execute_sync_plan(
        build_sync_plan(paths, Direction.CLI_TO_DESKTOP), dry_run=False, backup=True
    ).succeeded

    desktop_backups = list(backup_root.glob(f"*/desktop/conversations/{cid_a_prime}.db"))
    assert len(desktop_backups) == 1
    assert check_integrity(desktop_backups[0]) == (True, "ok")
    with readonly_connection(desktop_backups[0]) as conn:
        pre_desktop_steps = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
    with readonly_connection(paths.app_dir / "conversations" / f"{cid_a_prime}.db") as conn:
        post_desktop_steps = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
    assert pre_desktop_steps == 3
    assert post_desktop_steps == 4

    _bump_session(
        paths.app_dir,
        cid_a_prime,
        step_count=4,
        last_modified_time="2026-12-03 19:00:00.000000+00:00",
        new_step_payload=encode_fields([WireField(1, WIRE_LEN, b"back-sync-step")]),
    )
    assert execute_sync_plan(
        build_sync_plan(paths, Direction.DESKTOP_TO_CLI), dry_run=False, backup=True
    ).succeeded

    cli_backups = list(backup_root.glob(f"*/cli/conversations/{cid_a}.db"))
    assert len(cli_backups) == 1
    assert check_integrity(cli_backups[0]) == (True, "ok")
    with readonly_connection(cli_backups[0]) as conn:
        pre_cli_steps = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
    with readonly_connection(paths.cli_dir / "conversations" / f"{cid_a}.db") as conn:
        post_cli_steps = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
    assert pre_cli_steps == 3
    assert post_cli_steps == 5


def test_changed_since_watermark_equivalent_iso_formats() -> None:
    session = SessionSummary(
        session_id="20000000-0000-4000-8000-000000000001",
        store=StoreKind.DESKTOP,
        title="Test",
        project_id="p1",
        workspace_uris=(),
        source=12,
        step_count=2,
        last_modified_ms=0,
        created_ms=0,
        app_data_dir="antigravity",
        last_modified_time="2026-12-03T17:00:00Z",
    )
    assert (
        _changed_since_watermark(
            session,
            recorded_step_count=2,
            recorded_last_modified_time="2026-12-03 17:00:00+00:00",
        )
        is False
    )
    assert (
        _changed_since_watermark(
            session,
            recorded_step_count=2,
            recorded_last_modified_time="2026-12-03 16:59:59+00:00",
        )
        is True
    )
