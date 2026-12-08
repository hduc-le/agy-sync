"""End-to-end bidirectional sync, anti-loop, discovery filtering, and daemon guardrail tests."""

from __future__ import annotations

import http.server
import json
import os
import socket
import sqlite3
import threading
from typing import Any

import pytest

from agy_sync.discovery import build_session_trees, discover_store_sessions
from agy_sync.mapper import map_cid
from agy_sync.models import ActionKind, Direction, StoreKind, StorePaths
from agy_sync.protobuf import (
    WIRE_LEN,
    WireField,
    encode_fields,
    extract_metadata_parent_and_root,
    get_field,
    has_checkpoint_title,
    parse_fields,
)
from agy_sync.sqlite_io import check_integrity, readonly_connection
from agy_sync.sync_engine import build_sync_plan, execute_sync_plan
from tests.conftest import (
    create_conv_db,
    insert_summary_row,
    make_raw_summary_blob,
    make_trajectory_metadata_blob,
    snapshot_tree,
    write_project_json,
)


def _seed_cli_tree(paths: StorePaths) -> tuple[str, str, str]:
    """Seed a depth 0->1->2 CLI session tree with brain files, annotations, and protobuf paths."""
    root_cid = "10000000-0000-4000-8000-000000000001"
    child_cid = "10000000-0000-4000-8000-000000000002"
    grand_cid = "10000000-0000-4000-8000-000000000003"

    write_project_json(
        paths.config_dir,
        "proj-app.json",
        {
            "id": "proj-app-uuid",
            "name": "MyApp",
            "projectResources": {
                "resources": [{"gitFolder": {"folderUri": "file:///work/myapp"}}]
            },
        },
    )

    root_brain_ref = f"{paths.cli_dir.as_posix()}/brain/{root_cid}/plan.md"
    child_brain_ref = f"antigravity-cli/brain/{child_cid}/sub.md"

    root_step_payload = encode_fields(
        [
            WireField(
                10,
                WIRE_LEN,
                encode_fields(
                    [
                        WireField(1, WIRE_LEN, root_brain_ref.encode("utf-8")),
                        WireField(2, WIRE_LEN, child_brain_ref.encode("utf-8")),
                        WireField(3, WIRE_LEN, b"keep ~/.gemini/antigravity-cli literal"),
                    ]
                ),
            )
        ]
    )
    non_proto_step_payload = b"\xff\xfeNOT_PROTO_FORMAT_1" + root_brain_ref.encode("utf-8")
    gen_blob = encode_fields([WireField(1, WIRE_LEN, root_brain_ref.encode("utf-8"))])
    exec_blob = encode_fields([WireField(2, WIRE_LEN, child_brain_ref.encode("utf-8"))])

    root_meta = make_trajectory_metadata_blob(
        root_cid=root_cid,
        project_id="default-cli-project",
        workspace_uris=("file:///work/myapp/backend",),
    )
    child_meta = make_trajectory_metadata_blob(
        root_cid=root_cid,
        parent_cid=root_cid,
        project_id="default-cli-project",
        nesting_depth=1,
        extra_text=child_brain_ref,
    )
    grand_meta = make_trajectory_metadata_blob(
        root_cid=root_cid,
        parent_cid=child_cid,
        project_id="default-cli-project",
        nesting_depth=2,
    )

    create_conv_db(
        paths.cli_dir,
        cid=root_cid,
        trajectory_id="traj-root-keep-me",
        source_int=17,
        meta_blob=root_meta,
        steps=[
            (0, 1, 3, None, root_step_payload, 0),
            (1, 2, 3, None, non_proto_step_payload, 1),
        ],
        gen_metadata=[(0, gen_blob, 98765)],
        executor_metadata=[(0, exec_blob)],
    )
    create_conv_db(
        paths.cli_dir,
        cid=child_cid,
        trajectory_id="traj-child-keep-me",
        source_int=17,
        meta_blob=child_meta,
        steps=[(0, 1, 3, None, exec_blob, 0)],
    )
    create_conv_db(
        paths.cli_dir,
        cid=grand_cid,
        trajectory_id="traj-grand-keep-me",
        source_int=17,
        meta_blob=grand_meta,
        steps=[(0, 1, 3, None, encode_fields([WireField(1, WIRE_LEN, child_cid.encode())]), 0)],
    )

    insert_summary_row(
        paths.cli_dir,
        cid=root_cid,
        title="CLI Root Session",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///work/myapp/backend"],
        step_count=2,
        raw_summary=make_raw_summary_blob(
            title="CLI Root Session",
            step_count=2,
            trajectory_id="traj-root-keep-me",
            meta_blob=root_meta,
            source_enum=17,
            status_enum=2,
        ),
    )
    insert_summary_row(
        paths.cli_dir,
        cid=child_cid,
        title="Child Subagent",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///work/myapp/backend"],
        step_count=1,
        parent_conversation_id=root_cid,
        nesting_depth=1,
        agent_name="researcher",
        raw_summary=make_raw_summary_blob(
            title="Child Subagent",
            step_count=1,
            trajectory_id="traj-child-keep-me",
            meta_blob=child_meta,
            source_enum=17,
        ),
    )
    insert_summary_row(
        paths.cli_dir,
        cid=grand_cid,
        title="Grandchild Subagent",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///work/myapp/backend"],
        step_count=1,
        parent_conversation_id=child_cid,
        nesting_depth=2,
        agent_name="verifier",
        raw_summary=make_raw_summary_blob(
            title="Grandchild Subagent",
            step_count=1,
            trajectory_id="traj-grand-keep-me",
            meta_blob=grand_meta,
            source_enum=17,
        ),
    )

    brain_dir = paths.cli_dir / "brain" / root_cid
    (brain_dir / "scratch").mkdir(parents=True, exist_ok=True)
    (brain_dir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (brain_dir / "scratch" / "out.txt").write_text("ok", encoding="utf-8")
    (brain_dir / "escape_link").symlink_to(paths.config_dir)

    ann_dir = paths.cli_dir / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / f"{root_cid}.pbtxt").write_text(
        f'title:"CLI Root Session"\npath:"antigravity-cli/brain/{root_cid}/plan.md"\n',
        encoding="utf-8",
    )

    (paths.cli_dir / "conversations" / "legacy-old-session.pb").write_bytes(b"\x08\x01")
    return root_cid, child_cid, grand_cid


def _seed_desktop_session(paths: StorePaths) -> str:
    desk_cid = "20000000-0000-4000-8000-000000000001"
    brain_ref = f"antigravity/brain/{desk_cid}/notes.md"
    meta = make_trajectory_metadata_blob(
        root_cid=desk_cid,
        project_id="proj-app-uuid",
        workspace_uris=("file:///work/myapp",),
    )
    step_payload = encode_fields(
        [
            WireField(
                4,
                WIRE_LEN,
                encode_fields([WireField(1, WIRE_LEN, brain_ref.encode("utf-8"))]),
            )
        ]
    )
    create_conv_db(
        paths.app_dir,
        cid=desk_cid,
        trajectory_id="traj-desk-keep",
        source_int=1,
        meta_blob=meta,
        steps=[(0, 1, 3, None, step_payload, 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=desk_cid,
        title="Desktop Native Session",
        store=StoreKind.DESKTOP,
        project_id="proj-app-uuid",
        workspace_uris=["file:///work/myapp"],
        step_count=1,
        raw_summary=make_raw_summary_blob(
            title="Desktop Native Session",
            step_count=1,
            trajectory_id="traj-desk-keep",
            meta_blob=meta,
        ),
    )
    desk_brain = paths.app_dir / "brain" / desk_cid
    desk_brain.mkdir(parents=True, exist_ok=True)
    (desk_brain / "notes.md").write_text("desktop artifact", encoding="utf-8")
    return desk_cid


def test_discovery_filters_mirrors_ghosts_and_legacy_pb(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    valid_cid = "30000000-0000-4000-8000-000000000001"
    ghost_zero_cid = "30000000-0000-4000-8000-000000000002"
    ghost_0001_cid = "30000000-0000-4000-8000-000000000003"
    mirror_no_db = "30000000-0000-4000-8000-000000000004"
    mirror_with_db = "30000000-0000-4000-8000-000000000005"

    meta = make_trajectory_metadata_blob(root_cid=valid_cid, project_id="proj-x")
    create_conv_db(
        paths.app_dir,
        cid=valid_cid,
        trajectory_id="t1",
        source_int=1,
        meta_blob=meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=valid_cid,
        title="Valid Desktop",
        store=StoreKind.DESKTOP,
        project_id="proj-x",
        workspace_uris=[],
        step_count=1,
    )

    create_conv_db(
        paths.app_dir,
        cid=ghost_zero_cid,
        trajectory_id="t2",
        source_int=1,
        meta_blob=meta,
    )
    insert_summary_row(
        paths.app_dir,
        cid=ghost_zero_cid,
        title="",
        store=StoreKind.DESKTOP,
        project_id="proj-x",
        workspace_uris=[],
        step_count=0,
    )

    create_conv_db(
        paths.app_dir,
        cid=ghost_0001_cid,
        trajectory_id="t3",
        source_int=1,
        meta_blob=meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=ghost_0001_cid,
        title="Ghost 0001",
        store=StoreKind.DESKTOP,
        project_id="proj-x",
        workspace_uris=[],
        step_count=1,
        last_modified_time="0001-01-01 00:00:00+00:00",
    )

    insert_summary_row(
        paths.app_dir,
        cid=mirror_no_db,
        title="CLI Mirror No DB",
        store=StoreKind.DESKTOP,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=5,
        source_str="CORTEX_TRAJECTORY_SOURCE_CLI",
    )

    create_conv_db(
        paths.app_dir,
        cid=mirror_with_db,
        trajectory_id="t5",
        source_int=17,
        meta_blob=meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.app_dir,
        cid=mirror_with_db,
        title="CLI Mirror With DB",
        store=StoreKind.DESKTOP,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=5,
        source_str="CORTEX_TRAJECTORY_SOURCE_CLI",
    )

    (paths.app_dir / "conversations" / "legacy-only.pb").write_bytes(b"\x08\x01")

    disc = discover_store_sessions(paths.app_dir, StoreKind.DESKTOP)
    assert set(disc.sessions.keys()) == {valid_cid}
    assert disc.legacy_pb_ids == ("legacy-only",)


def test_e2e_cli_to_desktop_subagent_tree_and_zero_source_mutation(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    root_cid, child_cid, grand_cid = _seed_cli_tree(paths)
    cli_before = snapshot_tree(paths.cli_dir)

    plan = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan.create_count == 1
    assert plan.skip_count == 1

    dry_res = execute_sync_plan(plan, dry_run=True)
    assert dry_res.succeeded is True
    assert snapshot_tree(paths.app_dir) == {}
    assert not paths.resolved_state_file().exists()

    res = execute_sync_plan(plan, dry_run=False)
    assert res.succeeded is True
    assert res.applied_count == 1
    assert snapshot_tree(paths.cli_dir) == cli_before

    dst_root = map_cid(root_cid, Direction.CLI_TO_DESKTOP)
    dst_child = map_cid(child_cid, Direction.CLI_TO_DESKTOP)
    dst_grand = map_cid(grand_cid, Direction.CLI_TO_DESKTOP)

    for cid in (dst_root, dst_child, dst_grand):
        db_path = paths.app_dir / "conversations" / f"{cid}.db"
        assert db_path.is_file()
        ok, msg = check_integrity(db_path)
        assert ok and msg == "ok"

    with readonly_connection(paths.app_dir / "conversations" / f"{dst_root}.db") as conn:
        meta_row = conn.execute(
            "SELECT trajectory_id, cascade_id, trajectory_type, source FROM trajectory_meta"
        ).fetchone()
        assert tuple(meta_row) == ("traj-root-keep-me", dst_root, 4, 1)

        blob = conn.execute("SELECT data FROM trajectory_metadata_blob").fetchone()[0]
        parent_id, root_id = extract_metadata_parent_and_root(blob)
        assert parent_id is None
        assert root_id == dst_root
        assert get_field(parse_fields(blob), 18) == WireField(18, WIRE_LEN, b"proj-app-uuid")

        step0 = conn.execute("SELECT step_payload FROM steps WHERE idx = 0").fetchone()[0]
        inner_fields = parse_fields(parse_fields(step0)[0].value)  # type: ignore[arg-type]
        assert (
            inner_fields[0].value
            == f"{paths.app_dir.as_posix()}/brain/{dst_root}/plan.md".encode()
        )
        assert inner_fields[1].value == f"antigravity/brain/{dst_child}/sub.md".encode()
        assert inner_fields[2].value == b"keep ~/.gemini/antigravity-cli literal"

        step1 = conn.execute("SELECT step_payload FROM steps WHERE idx = 1").fetchone()[0]
        assert step1.startswith(b"\xff\xfeNOT_PROTO_FORMAT_1")

        ckpt = conn.execute(
            "SELECT step_payload FROM steps WHERE step_type = 23 AND status = 3"
        ).fetchone()
        assert ckpt is not None and has_checkpoint_title(ckpt[0])

        gen_row = conn.execute("SELECT data, size FROM gen_metadata WHERE idx = 0").fetchone()
        assert gen_row[1] == 98765
        assert (
            parse_fields(gen_row[0])[0].value
            == f"{paths.app_dir.as_posix()}/brain/{dst_root}/plan.md".encode()
        )

    with readonly_connection(paths.app_dir / "conversations" / f"{dst_grand}.db") as conn:
        blob = conn.execute("SELECT data FROM trajectory_metadata_blob").fetchone()[0]
        assert extract_metadata_parent_and_root(blob) == (dst_child, dst_root)

    with readonly_connection(paths.app_dir / "conversation_summaries.db") as conn:
        rows = {
            r["conversation_id"]: dict(r)
            for r in conn.execute("SELECT * FROM conversation_summaries").fetchall()
        }
        assert set(rows.keys()) == {dst_root, dst_child, dst_grand}
        assert rows[dst_root]["app_data_dir"] == "antigravity"
        assert rows[dst_root]["source"] == ""
        assert rows[dst_root]["project_id"] == "proj-app-uuid"
        assert rows[dst_child]["parent_conversation_id"] == dst_root
        assert rows[dst_grand]["parent_conversation_id"] == dst_child
        assert get_field(parse_fields(rows[dst_root]["raw_summary"]), 20) is None

        parents = {
            r["conversation_id"]: r["parent_id"]
            for r in conn.execute("SELECT * FROM conversation_parents").fetchall()
        }
        assert parents == {dst_child: dst_root, dst_grand: dst_child}

        fts = conn.execute(
            "SELECT title, project FROM conversations_fts "
            "WHERE conversation_id = ? AND chunk_index = -1",
            (dst_root,),
        ).fetchone()
        assert fts is not None
        assert fts["title"] == "CLI Root Session"
        assert fts["project"] == "MyApp"

    proto_cache = paths.app_dir / "agyhub_summaries_proto.pb"
    assert proto_cache.is_file()
    top_fields = parse_fields(proto_cache.read_bytes())
    assert sum(1 for f in top_fields if f.field_number == 1) == 3
    assert sum(1 for f in top_fields if f.field_number == 2) == 3

    dst_brain = paths.app_dir / "brain" / dst_root
    assert (dst_brain / "plan.md").read_text(encoding="utf-8") == "# Plan\n"
    assert (dst_brain / "scratch" / "out.txt").read_text(encoding="utf-8") == "ok"
    assert not (dst_brain / "escape_link").exists()

    ann_text = (paths.app_dir / "annotations" / f"{dst_root}.pbtxt").read_text(encoding="utf-8")
    assert f"antigravity/brain/{dst_root}/plan.md" in ann_text


def test_e2e_desktop_to_cli_and_zero_source_mutation(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    desk_cid = _seed_desktop_session(paths)
    desk_before = snapshot_tree(paths.app_dir)

    plan = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan.create_count == 1
    res = execute_sync_plan(plan, dry_run=False)
    assert res.succeeded is True
    assert res.applied_count == 1
    assert snapshot_tree(paths.app_dir) == desk_before

    dst_cid = map_cid(desk_cid, Direction.DESKTOP_TO_CLI)
    with readonly_connection(paths.cli_dir / "conversations" / f"{dst_cid}.db") as conn:
        meta_row = conn.execute(
            "SELECT trajectory_id, cascade_id, source FROM trajectory_meta"
        ).fetchone()
        assert tuple(meta_row) == ("traj-desk-keep", dst_cid, 17)
        step0 = conn.execute("SELECT step_payload FROM steps WHERE idx = 0").fetchone()[0]
        inner = parse_fields(parse_fields(step0)[0].value)  # type: ignore[arg-type]
        assert inner[0].value == f"antigravity-cli/brain/{dst_cid}/notes.md".encode()

    with readonly_connection(paths.cli_dir / "conversation_summaries.db") as conn:
        row = conn.execute(
            "SELECT app_data_dir, source, project_id FROM conversation_summaries "
            "WHERE conversation_id = ?",
            (dst_cid,),
        ).fetchone()
        assert tuple(row) == ("antigravity-cli", "", "default-cli-project")
        fts = conn.execute(
            "SELECT project FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1",
            (dst_cid,),
        ).fetchone()
        assert fts["project"] == "CLI Project"

    cli_cache = paths.cli_dir / "jetbox_summaries_proto.pb"
    assert cli_cache.is_file()
    top = parse_fields(cli_cache.read_bytes())
    assert sum(1 for f in top if f.field_number == 1) == 1
    assert sum(1 for f in top if f.field_number == 2) == 0


def test_anti_loop_idempotency_stateless_update_and_conflict(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    root_cid, _, _ = _seed_cli_tree(paths)
    desk_cid = _seed_desktop_session(paths)

    plan1 = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan1.create_count == 2
    res1 = execute_sync_plan(plan1, dry_run=False)
    assert res1.succeeded is True
    assert res1.applied_count == 2

    plan2 = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan2.create_count == 0
    assert plan2.update_count == 0
    assert plan2.conflict_count == 0
    assert plan2.up_to_date_count == 4
    back_sync_actions = [a for a in plan2.actions if a.is_back_sync]
    assert len(back_sync_actions) == 2
    assert all(a.kind is ActionKind.UP_TO_DATE for a in back_sync_actions)

    state_file = paths.resolved_state_file()
    assert state_file.is_file()
    state_file.unlink()

    plan_stateless = build_sync_plan(paths, Direction.BIDIRECTIONAL)
    assert plan_stateless.create_count == 0
    assert plan_stateless.update_count == 0
    assert plan_stateless.conflict_count == 0
    assert plan_stateless.up_to_date_count == 4
    assert sum(1 for a in plan_stateless.actions if a.is_back_sync) == 2

    with sqlite3.connect(str(paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 5, "
            "last_modified_time = '2026-12-03 18:00:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (root_cid,),
        )
        conn.commit()

    plan_update = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_update.update_count == 1
    res_update = execute_sync_plan(plan_update, dry_run=False)
    assert res_update.succeeded is True
    assert res_update.applied_count == 1

    dst_root = map_cid(root_cid, Direction.CLI_TO_DESKTOP)
    with readonly_connection(paths.app_dir / "conversation_summaries.db") as conn:
        step_count = conn.execute(
            "SELECT step_count FROM conversation_summaries WHERE conversation_id = ?",
            (dst_root,),
        ).fetchone()[0]
        assert step_count == 5

    with sqlite3.connect(str(paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 7, "
            "last_modified_time = '2026-12-03 19:00:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (root_cid,),
        )
        conn.commit()
    with sqlite3.connect(str(paths.app_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 9, "
            "last_modified_time = '2026-12-03 19:30:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (dst_root,),
        )
        conn.commit()

    plan_conflict = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    assert plan_conflict.conflict_count == 1
    assert plan_conflict.has_changes is False

    plan_force = build_sync_plan(paths, Direction.CLI_TO_DESKTOP, force=True)
    assert plan_force.update_count == 2
    fwd_updates = [
        a for a in plan_force.actions if a.kind is ActionKind.UPDATE and not a.is_back_sync
    ]
    back_updates = [a for a in plan_force.actions if a.kind is ActionKind.UPDATE and a.is_back_sync]
    assert len(fwd_updates) == 1
    assert len(back_updates) == 1
    res_force = execute_sync_plan(plan_force, dry_run=False)
    assert res_force.succeeded is True
    assert res_force.applied_count == 2
    cli_cids = set(discover_store_sessions(paths.cli_dir, StoreKind.CLI).sessions.keys())
    assert map_cid(desk_cid, Direction.DESKTOP_TO_CLI) in cli_cids


def test_daemon_guardrails_block_live_and_support_live_rpc(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    _seed_cli_tree(paths)
    _seed_desktop_session(paths)

    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            rpc_calls.append((self.path, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        desk_daemon_dir = paths.app_dir / "daemon"
        desk_daemon_dir.mkdir(parents=True, exist_ok=True)
        (desk_daemon_dir / f"hub_{port}.json").write_text(
            json.dumps({"pid": os.getpid(), "httpPort": port, "csrfToken": "tok-123"}),
            encoding="utf-8",
        )

        plan_desk = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
        assert plan_desk.daemon_status.desktop_running is True

        dry_res = execute_sync_plan(plan_desk, dry_run=True)
        assert dry_res.succeeded is True

        blocked_res = execute_sync_plan(plan_desk, dry_run=False, live_rpc=False)
        assert blocked_res.succeeded is False
        assert blocked_res.blocked_reason is not None
        assert "Desktop daemon is running" in blocked_res.blocked_reason

        rpc_res = execute_sync_plan(plan_desk, dry_run=False, live_rpc=True)
        assert rpc_res.succeeded is True
        assert rpc_res.applied_count == 1
        write_calls = [body for path, body in rpc_calls if path.endswith("/JetboxWriteSummary")]
        ann_calls = [
            body for path, body in rpc_calls if path.endswith("/UpdateConversationAnnotations")
        ]
        assert len(write_calls) >= 1
        assert "cascadeId" in write_calls[0]
        assert isinstance(write_calls[0].get("summary"), dict)
        assert write_calls[0]["summary"]["source"] == "CORTEX_TRAJECTORY_SOURCE_UNSPECIFIED"
        assert len(ann_calls) == 1
        assert ann_calls[0].get("mergeAnnotations") is True
        assert not (paths.app_dir / "agyhub_summaries_proto.pb").exists()

        # Verify SSH-Remote daemon file naming (ls_<hash>.json) is also detected.
        (desk_daemon_dir / f"hub_{port}.json").unlink()
        (desk_daemon_dir / "ls_14b5b8b4e06bc747.json").write_text(
            json.dumps({"pid": os.getpid(), "httpPort": port, "csrfToken": "tok-ssh"}),
            encoding="utf-8",
        )
        plan_ssh_desk = build_sync_plan(paths, Direction.CLI_TO_DESKTOP, force=True)
        assert plan_ssh_desk.daemon_status.desktop_running is True
        blocked_ssh = execute_sync_plan(plan_ssh_desk, dry_run=False, live_rpc=False)
        assert blocked_ssh.succeeded is False
        assert blocked_ssh.blocked_reason is not None
    finally:
        server.shutdown()
        server.server_close()

    cli_daemon_dir = paths.cli_dir / "daemon"
    cli_daemon_dir.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        cli_port = sock.getsockname()[1]
    (cli_daemon_dir / f"hub_{cli_port}.json").write_text(
        json.dumps({"pid": os.getpid(), "httpPort": cli_port}),
        encoding="utf-8",
    )

    plan_cli = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    assert plan_cli.daemon_status.cli_running is True

    blocked_cli = execute_sync_plan(plan_cli, dry_run=False, allow_live=False)
    assert blocked_cli.succeeded is False
    assert blocked_cli.blocked_reason is not None
    assert "CLI daemon is running" in blocked_cli.blocked_reason

    allowed_cli = execute_sync_plan(plan_cli, dry_run=False, allow_live=True)
    assert allowed_cli.succeeded is True
    assert allowed_cli.applied_count == 1


def test_build_session_trees_is_cycle_safe(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    c1 = "40000000-0000-4000-8000-000000000001"
    c2 = "40000000-0000-4000-8000-000000000002"
    meta = make_trajectory_metadata_blob(root_cid=c1, project_id="default-cli-project")
    for cid in (c1, c2):
        create_conv_db(
            paths.cli_dir,
            cid=cid,
            trajectory_id=f"t-{cid}",
            source_int=17,
            meta_blob=meta,
            steps=[(0, 1, 3, None, b"", 0)],
        )
    insert_summary_row(
        paths.cli_dir,
        cid=c1,
        title="Root",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=1,
    )
    insert_summary_row(
        paths.cli_dir,
        cid=c2,
        title="Child",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=1,
        parent_conversation_id=c1,
        nesting_depth=1,
    )
    with sqlite3.connect(str(paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) "
            "VALUES (?, ?)",
            (c1, c2),
        )
        conn.commit()

    disc = discover_store_sessions(paths.cli_dir, StoreKind.CLI)
    trees = build_session_trees(disc)
    assert isinstance(trees, list)


def test_discovery_hydrates_parent_id_from_conversation_parents_when_nesting_depth_nonzero(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    root_cid = "60000000-0000-4000-8000-000000000001"
    child_cid = "60000000-0000-4000-8000-000000000002"
    meta = make_trajectory_metadata_blob(root_cid=root_cid, project_id="default-cli-project")
    for cid in (root_cid, child_cid):
        create_conv_db(
            paths.cli_dir,
            cid=cid,
            trajectory_id=f"t-{cid}",
            source_int=17,
            meta_blob=meta,
            steps=[(0, 1, 3, None, b"", 0)],
        )
    insert_summary_row(
        paths.cli_dir,
        cid=root_cid,
        title="Root",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=1,
    )
    insert_summary_row(
        paths.cli_dir,
        cid=child_cid,
        title="Child",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=[],
        step_count=1,
        parent_conversation_id="",
        nesting_depth=2,
    )
    with sqlite3.connect(str(paths.cli_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) "
            "VALUES (?, ?)",
            (child_cid, root_cid),
        )
        conn.commit()

    disc = discover_store_sessions(paths.cli_dir, StoreKind.CLI)
    assert disc.sessions[child_cid].parent_conversation_id == root_cid
    assert disc.sessions[child_cid].nesting_depth == 2


def test_sync_rewrites_swarm_metadata_uuids_and_paths(isolated_paths: StorePaths) -> None:
    paths = isolated_paths
    root_cid, child_cid, _ = _seed_cli_tree(paths)
    orphan_worker_cid = "99999999-0000-4000-8000-000000000099"

    src_swarm_dir = paths.cli_dir / "brain" / root_cid / ".system_generated" / "swarm"
    src_swarm_dir.mkdir(parents=True, exist_ok=True)
    (src_swarm_dir / "swarm.json").write_text(
        json.dumps({"version": 1, "backend": "local", "swarm_id": root_cid}),
        encoding="utf-8",
    )
    (src_swarm_dir / "members.json").write_text(
        json.dumps(
            {
                "title": "Test Swarm",
                "members": {
                    "coordinator": {
                        "conversation_id": root_cid,
                        "role": "coordinator",
                        "killed": False,
                    },
                    "worker-a": {
                        "conversation_id": child_cid,
                        "role": "worker",
                        "killed": False,
                    },
                    "old-worker": {
                        "conversation_id": orphan_worker_cid,
                        "role": "worker",
                        "killed": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (src_swarm_dir / "board.jsonl").write_text(
        json.dumps(
            {
                "seq": 1,
                "text": (
                    f"Artifact at {paths.cli_dir.as_posix()}/brain/{root_cid}/plan.md "
                    f"for {root_cid}"
                ),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    before_src_swarm = snapshot_tree(src_swarm_dir)

    plan = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    res = execute_sync_plan(plan, dry_run=False)
    assert res.succeeded is True
    assert res.applied_count == 1
    assert snapshot_tree(src_swarm_dir) == before_src_swarm

    dst_root = map_cid(root_cid, Direction.CLI_TO_DESKTOP)
    dst_child = map_cid(child_cid, Direction.CLI_TO_DESKTOP)
    dst_swarm_dir = paths.app_dir / "brain" / dst_root / ".system_generated" / "swarm"

    swarm_meta = json.loads((dst_swarm_dir / "swarm.json").read_text(encoding="utf-8"))
    assert swarm_meta["swarm_id"] == dst_root

    members_meta = json.loads((dst_swarm_dir / "members.json").read_text(encoding="utf-8"))
    assert members_meta["members"]["coordinator"]["conversation_id"] == dst_root
    assert members_meta["members"]["worker-a"]["conversation_id"] == dst_child
    assert members_meta["members"]["old-worker"]["conversation_id"] == orphan_worker_cid

    board_text = (dst_swarm_dir / "board.jsonl").read_text(encoding="utf-8")
    assert f"{paths.app_dir.as_posix()}/brain/{dst_root}/plan.md" in board_text
    assert root_cid not in board_text

    # Verify back-sync Desktop -> CLI restores original root_cid and child_cid in swarm metadata.
    with sqlite3.connect(str(paths.app_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 10, "
            "last_modified_time = '2026-12-04 12:00:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (dst_root,),
        )
        conn.commit()
    back_plan = build_sync_plan(paths, Direction.DESKTOP_TO_CLI)
    back_res = execute_sync_plan(back_plan, dry_run=False)
    assert back_res.succeeded is True
    assert back_res.applied_count == 1

    restored_swarm = json.loads((src_swarm_dir / "swarm.json").read_text(encoding="utf-8"))
    restored_members = json.loads((src_swarm_dir / "members.json").read_text(encoding="utf-8"))
    assert restored_swarm["swarm_id"] == root_cid
    assert restored_members["members"]["coordinator"]["conversation_id"] == root_cid
    assert restored_members["members"]["worker-a"]["conversation_id"] == child_cid


def test_clone_as_new_creates_standalone_sessions_and_preserves_ledger(
    isolated_paths: StorePaths,
) -> None:
    paths = isolated_paths
    root_cid, child_cid, grand_cid = _seed_cli_tree(paths)

    # First perform a normal CLI -> Desktop sync so an origin<->mirror ledger record exists.
    first_plan = build_sync_plan(paths, Direction.CLI_TO_DESKTOP)
    first_res = execute_sync_plan(first_plan, dry_run=False)
    assert first_res.succeeded is True
    assert first_res.applied_count == 1

    desktop_mirror_cid = map_cid(root_cid, Direction.CLI_TO_DESKTOP)
    state_file = paths.resolved_state_file()
    ledger_before = state_file.read_text(encoding="utf-8")
    desktop_before = snapshot_tree(paths.app_dir)

    # Clone Desktop mirror -> CLI as a brand-new standalone session using an 8-char prefix.
    clone_plan_1 = build_sync_plan(
        paths,
        Direction.DESKTOP_TO_CLI,
        session_ids={desktop_mirror_cid[:8]},
        as_new=True,
    )
    assert len(clone_plan_1.actions) == 1
    act_1 = clone_plan_1.actions[0]
    assert act_1.kind is ActionKind.CREATE
    assert act_1.is_clone is True
    assert act_1.is_back_sync is False
    clone_root_1 = act_1.target_session_id
    assert clone_root_1 not in {root_cid, desktop_mirror_cid}
    assert len(act_1.id_map) == 3
    assert set(act_1.id_map.values()).isdisjoint({root_cid, child_cid, grand_cid})

    res_1 = execute_sync_plan(clone_plan_1, dry_run=False)
    assert res_1.succeeded is True
    assert res_1.applied_count == 1

    # Source Desktop store and existing sync ledger must remain byte-for-byte untouched.
    assert snapshot_tree(paths.app_dir) == desktop_before
    assert state_file.read_text(encoding="utf-8") == ledger_before

    # Verify cloned DB has fresh cascade_id, fresh trajectory_id, source=17, and passes integrity.
    clone_db_1 = paths.cli_dir / "conversations" / f"{clone_root_1}.db"
    assert clone_db_1.is_file()
    with readonly_connection(clone_db_1) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        orig_tid = None
        with readonly_connection(
            paths.app_dir / "conversations" / f"{desktop_mirror_cid}.db"
        ) as src_conn:
            orig_tid = src_conn.execute("SELECT trajectory_id FROM trajectory_meta").fetchone()[0]
        cloned_tid, cloned_cid, cloned_src = conn.execute(
            "SELECT trajectory_id, cascade_id, source FROM trajectory_meta"
        ).fetchone()
        assert cloned_cid == clone_root_1
        assert cloned_src == 17
        assert cloned_tid != orig_tid

    # Cloning a second time produces a second distinct standalone clone without overwriting #1.
    clone_plan_2 = build_sync_plan(
        paths,
        Direction.DESKTOP_TO_CLI,
        session_ids={desktop_mirror_cid},
        as_new=True,
    )
    clone_root_2 = clone_plan_2.actions[0].target_session_id
    assert clone_root_2 not in {root_cid, desktop_mirror_cid, clone_root_1}
    res_2 = execute_sync_plan(clone_plan_2, dry_run=False)
    assert res_2.succeeded is True
    assert (paths.cli_dir / "conversations" / f"{clone_root_2}.db").is_file()
    assert state_file.read_text(encoding="utf-8") == ledger_before


def test_clone_as_new_validation_errors(isolated_paths: StorePaths) -> None:
    with pytest.raises(ValueError, match="single direction"):
        build_sync_plan(
            isolated_paths,
            Direction.BIDIRECTIONAL,
            session_ids={"11111111-0000-4000-8000-000000000001"},
            as_new=True,
        )
    with pytest.raises(ValueError, match="at least one --session"):
        build_sync_plan(
            isolated_paths,
            Direction.CLI_TO_DESKTOP,
            session_ids=None,
            as_new=True,
        )

