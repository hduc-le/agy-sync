"""CLI tests for status, projects, plan, sync (dry-run default vs --apply), and --json."""

from __future__ import annotations

import json

import pytest

from agy_sync.cli import main
from agy_sync.models import StoreKind, StorePaths
from tests.conftest import (
    create_conv_db,
    insert_summary_row,
    make_raw_summary_blob,
    make_trajectory_metadata_blob,
    snapshot_tree,
    write_project_json,
)


def _path_args(paths: StorePaths) -> list[str]:
    return [
        "--cli-dir",
        str(paths.cli_dir),
        "--app-dir",
        str(paths.app_dir),
        "--config-dir",
        str(paths.config_dir),
        "--state-file",
        str(paths.resolved_state_file()),
    ]


def _seed_one_cli_session(paths: StorePaths) -> str:
    cid = "50000000-0000-4000-8000-000000000001"
    write_project_json(
        paths.config_dir,
        "p1.json",
        {
            "id": "p1-id",
            "name": "DemoProj",
            "projectResources": {"resources": [{"folderUri": "file:///demo/proj"}]},
        },
    )
    meta = make_trajectory_metadata_blob(
        root_cid=cid,
        project_id="default-cli-project",
        workspace_uris=("file:///demo/proj",),
    )
    create_conv_db(
        paths.cli_dir,
        cid=cid,
        trajectory_id="traj-cli-1",
        source_int=17,
        meta_blob=meta,
        steps=[(0, 1, 3, None, b"", 0)],
    )
    insert_summary_row(
        paths.cli_dir,
        cid=cid,
        title="Demo CLI Session",
        store=StoreKind.CLI,
        project_id="default-cli-project",
        workspace_uris=["file:///demo/proj"],
        step_count=1,
        raw_summary=make_raw_summary_blob(
            title="Demo CLI Session",
            step_count=1,
            trajectory_id="traj-cli-1",
            meta_blob=meta,
        ),
    )
    return cid


def test_cli_status_and_projects_json(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_one_cli_session(isolated_paths)

    rc = main(["status", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["stores"]["cli"]["root_sessions"] == 1
    assert status_data["stores"]["desktop"]["root_sessions"] == 0
    assert status_data["projects_count"] == 1

    rc = main(["projects", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    proj_data = json.loads(capsys.readouterr().out)
    assert len(proj_data) == 1
    assert proj_data[0]["project_id"] == "p1-id"
    assert proj_data[0]["name"] == "DemoProj"


def test_cli_plan_and_sync_default_dry_run_vs_apply(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_one_cli_session(isolated_paths)
    cli_before = snapshot_tree(isolated_paths.cli_dir)
    app_before = snapshot_tree(isolated_paths.app_dir)

    rc = main(["plan", "--direction", "both", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert plan_data["summary"]["create"] == 1
    assert snapshot_tree(isolated_paths.app_dir) == app_before

    rc = main(["sync", "--direction", "both", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    dry_data = json.loads(capsys.readouterr().out)
    assert dry_data["dry_run"] is True
    assert dry_data["applied_count"] == 0
    assert snapshot_tree(isolated_paths.app_dir) == app_before
    assert not isolated_paths.resolved_state_file().exists()

    rc = main(["--dry-run", "--direction", "both", *_path_args(isolated_paths)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert snapshot_tree(isolated_paths.app_dir) == app_before

    rc = main(["sync", "--apply", "--direction", "both", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    apply_data = json.loads(capsys.readouterr().out)
    assert apply_data["dry_run"] is False
    assert apply_data["succeeded"] is True
    assert apply_data["applied_count"] == 1
    assert snapshot_tree(isolated_paths.cli_dir) == cli_before
    assert isolated_paths.resolved_state_file().is_file()


def test_cli_back_sync_json_and_text_output(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3

    from agy_sync.mapper import map_cid
    from agy_sync.models import Direction

    cid = _seed_one_cli_session(isolated_paths)
    mirror_cid = map_cid(cid, Direction.CLI_TO_DESKTOP)

    rc = main(["sync", "--apply", "--direction", "cli-to-desktop", *_path_args(isolated_paths)])
    assert rc == 0
    capsys.readouterr()

    with sqlite3.connect(str(isolated_paths.app_dir / "conversation_summaries.db")) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 4, "
            "last_modified_time = '2026-12-03 18:00:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (mirror_cid,),
        )
        conn.commit()

    rc = main(["plan", "--direction", "both", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    plan_data = json.loads(capsys.readouterr().out)
    back_actions = [a for a in plan_data["actions"] if a["is_back_sync"]]
    assert len(back_actions) == 1
    assert back_actions[0]["kind"] == "update"
    assert back_actions[0]["target_session_id"] == cid

    rc = main(["plan", "--direction", "both", *_path_args(isolated_paths)])
    assert rc == 0
    text_out = capsys.readouterr().out
    assert "[back-sync]" in text_out
    assert "back-sync fast-forward" in text_out

    rc = main(["sync", "--apply", "--direction", "both", "--json", *_path_args(isolated_paths)])
    assert rc == 0
    sync_data = json.loads(capsys.readouterr().out)
    assert sync_data["succeeded"] is True
    assert sync_data["applied_count"] == 1
    assert sync_data["outcomes"][0]["is_back_sync"] is True
    assert sync_data["outcomes"][0]["target_session_id"] == cid


def test_format_title_truncates_with_ellipsis() -> None:
    from agy_sync.cli import _format_title

    short = "Short title\nwith newline"
    assert _format_title(short) == "Short title with newline"

    long_title = (
        "Answer briefly without running any tools: "
        "(1) Do you have a full context of the project?"
    )
    formatted = _format_title(long_title, max_len=60)
    assert len(formatted) <= 60
    assert formatted.endswith("...")
    assert not formatted.endswith(" ...")


def test_cli_as_new_validation_and_clone_output(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cid = _seed_one_cli_session(isolated_paths)

    rc_both = main(
        [
            "plan",
            "--direction",
            "both",
            "-s",
            cid,
            "--as-new",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_both == 2
    assert "single direction" in capsys.readouterr().err

    rc_no_session = main(
        [
            "sync",
            "--direction",
            "cli-to-desktop",
            "--as-new",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_no_session == 2
    assert "--session" in capsys.readouterr().err

    rc_plan = main(
        [
            "plan",
            "--direction",
            "cli-to-desktop",
            "-s",
            cid[:8],
            "--as-new",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_plan == 0
    plan_txt = capsys.readouterr().out
    assert "[clone]" in plan_txt

    rc_apply = main(
        [
            "sync",
            "--direction",
            "cli-to-desktop",
            "-s",
            cid[:8],
            "--as-new",
            "--apply",
            "--json",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_apply == 0
    res_data = json.loads(capsys.readouterr().out)
    assert res_data["succeeded"] is True
    assert res_data["applied_count"] == 1
    assert res_data["outcomes"][0]["is_clone"] is True
    assert not isolated_paths.resolved_state_file().exists()
