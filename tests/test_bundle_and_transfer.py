"""Isolated security, correctness, and topology tests for bundle export/import and SSH transfer."""

from __future__ import annotations

import io
import json
import shlex
import sqlite3
import tarfile
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agy_sync.bundle import (
    BundleError,
    build_import_replacements,
    export_sessions,
    import_bundle,
    import_cid,
    parse_workspace_mapping,
    remap_workspace_uris,
)
from agy_sync.cli import main
from agy_sync.models import ActionKind, DaemonInfo, DaemonStatus, StoreKind, StorePaths
from agy_sync.protobuf import WIRE_LEN, WireField, encode_fields, parse_fields
from agy_sync.transfer import (
    build_remote_export_command,
    build_remote_import_command,
    build_ssh_argv,
    parse_endpoint,
    transfer_sessions,
)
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


def _make_store_paths(root: Path) -> StorePaths:
    cli_dir = root / "antigravity-cli"
    app_dir = root / "antigravity"
    config_dir = root / "config"
    for d in (
        cli_dir / "conversations",
        app_dir / "conversations",
        config_dir / "projects",
    ):
        d.mkdir(parents=True, exist_ok=True)
    return StorePaths(
        cli_dir=cli_dir,
        app_dir=app_dir,
        config_dir=config_dir,
        state_file=root / "agy-sync" / "state.json",
        backup_dir=root / "agy-sync" / "backups",
    )


def _seed_rich_session(
    store_dir: Path,
    *,
    store: StoreKind,
    root_cid: str,
    sub_cid: str | None = None,
    title: str = "Cross-Host Session",
    step_count: int = 3,
    last_modified_time: str = "2026-12-05 10:00:00.000000+00:00",
    workspace_uri: str = "file:///home/alice/repo",
    source_store_dir_override: str | None = None,
    root_traj_id: str = "traj-root-001",
    sub_traj_id: str = "traj-sub-001",
) -> None:
    src_prefix = source_store_dir_override or store_dir.resolve().as_posix()
    src_int = store.trajectory_source_int
    proj_id = "default-cli-project" if store is StoreKind.CLI else "src-desktop-proj"

    root_meta = make_trajectory_metadata_blob(
        root_cid=root_cid,
        project_id=proj_id,
        workspace_uris=(workspace_uri,),
        extra_text=f"workspace={workspace_uri}",
    )
    step_payload = encode_fields(
        [
            WireField(
                1,
                WIRE_LEN,
                f"artifact at {src_prefix}/brain/{root_cid}/plan.md in {workspace_uri}".encode(),
            )
        ]
    )
    gen_blob = encode_fields(
        [
            WireField(
                1,
                WIRE_LEN,
                f"ref file://{src_prefix}/brain/{root_cid}/notes.md".encode(),
            )
        ]
    )
    steps = [
        (i, 1, 3, None, step_payload if i == 0 else b"", 0)
        for i in range(step_count)
    ]
    (store_dir / "conversations" / f"{root_cid}.db").unlink(missing_ok=True)
    create_conv_db(
        store_dir,
        cid=root_cid,
        trajectory_id=root_traj_id,
        source_int=src_int,
        meta_blob=root_meta,
        steps=steps,
        gen_metadata=[(0, gen_blob, len(gen_blob))],
    )
    insert_summary_row(
        store_dir,
        cid=root_cid,
        title=title,
        store=store,
        project_id=proj_id,
        workspace_uris=[workspace_uri],
        step_count=step_count,
        last_modified_time=last_modified_time,
        raw_summary=make_raw_summary_blob(
            title=title,
            step_count=step_count,
            trajectory_id=root_traj_id,
            meta_blob=root_meta,
            source_enum=src_int,
        ),
    )

    brain_dir = store_dir / "brain" / root_cid
    swarm_dir = brain_dir / ".system_generated" / "swarm"
    swarm_dir.mkdir(parents=True, exist_ok=True)
    (brain_dir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (swarm_dir / "swarm.json").write_text(
        json.dumps({"swarm_id": root_cid, "title": "test swarm"}),
        encoding="utf-8",
    )
    members_payload: dict[str, Any] = {
        "members": {
            "coordinator": {"conversation_id": root_cid},
        }
    }
    if sub_cid is not None:
        members_payload["members"]["worker"] = {"conversation_id": sub_cid}
    (swarm_dir / "members.json").write_text(json.dumps(members_payload), encoding="utf-8")
    (swarm_dir / "board.jsonl").write_text(
        json.dumps(
            {
                "seq": 1,
                "text": f"see {src_prefix}/brain/{root_cid}/plan.md and {workspace_uri}",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ann_dir = store_dir / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / f"{root_cid}.pbtxt").write_text(
        f'title:"{title}"\npath:"{src_prefix}/brain/{root_cid}/plan.md"\n',
        encoding="utf-8",
    )

    if sub_cid is not None:
        (store_dir / "conversations" / f"{sub_cid}.db").unlink(missing_ok=True)
        sub_meta = make_trajectory_metadata_blob(
            root_cid=root_cid,
            parent_cid=root_cid,
            project_id=proj_id,
            workspace_uris=(workspace_uri,),
            nesting_depth=1,
        )
        create_conv_db(
            store_dir,
            cid=sub_cid,
            trajectory_id=sub_traj_id,
            source_int=src_int,
            meta_blob=sub_meta,
            steps=[(0, 1, 3, None, step_payload, 0)],
        )
        insert_summary_row(
            store_dir,
            cid=sub_cid,
            title="Subagent Worker",
            store=store,
            project_id=proj_id,
            workspace_uris=[workspace_uri],
            step_count=1,
            last_modified_time=last_modified_time,
            parent_conversation_id=root_cid,
            nesting_depth=1,
            raw_summary=make_raw_summary_blob(
                title="Subagent Worker",
                step_count=1,
                trajectory_id=sub_traj_id,
                meta_blob=sub_meta,
                source_enum=src_int,
            ),
        )


def _write_raw_tar(tar_path: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
    with tarfile.open(tar_path, mode="w:gz") as tf:
        for info, payload in entries:
            if payload is not None:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            else:
                tf.addfile(info)
    return tar_path


def _file_member(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.REGTYPE
    info.size = len(data)
    return info, data


def _rewrite_bundle_manifest(
    src_bundle: Path,
    dst_bundle: Path,
    mutator: Any,
) -> Path:
    with tarfile.open(src_bundle, mode="r:gz") as tf_in:
        items: dict[str, bytes] = {}
        for m in tf_in.getmembers():
            if m.isfile():
                extracted = tf_in.extractfile(m)
                assert extracted is not None
                items[m.name] = extracted.read()

    manifest = json.loads(items["manifest.json"].decode("utf-8"))
    mutator(manifest, items)
    items["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    entries = [_file_member(name, data) for name, data in sorted(items.items())]
    return _write_raw_tar(dst_bundle, entries)


def test_tarball_security_rejects_traversal_absolute_and_special_members(
    tmp_path: Path,
    isolated_paths: StorePaths,
) -> None:
    bad_cases: list[tuple[str, list[tuple[tarfile.TarInfo, bytes | None]]]] = []

    bad_cases.append(("traversal_dotdot", [_file_member("../evil.txt", b"boom")]))
    bad_cases.append(("traversal_nested", [_file_member("conversations/../../evil.db", b"boom")]))
    bad_cases.append(("absolute_path", [_file_member("/etc/passwd", b"boom")]))

    sym = tarfile.TarInfo(name="conversations/link.db")
    sym.type = tarfile.SYMTYPE
    sym.linkname = "/etc/passwd"
    bad_cases.append(("symlink", [(sym, None)]))

    lnk = tarfile.TarInfo(name="conversations/hard.db")
    lnk.type = tarfile.LNKTYPE
    lnk.linkname = "manifest.json"
    bad_cases.append(("hardlink", [(lnk, None)]))

    fifo = tarfile.TarInfo(name="conversations/pipe")
    fifo.type = tarfile.FIFOTYPE
    bad_cases.append(("fifo", [(fifo, None)]))

    chrdev = tarfile.TarInfo(name="conversations/devnull")
    chrdev.type = tarfile.CHRTYPE
    bad_cases.append(("chrdev", [(chrdev, None)]))

    for label, entries in bad_cases:
        tar_path = _write_raw_tar(tmp_path / f"{label}.tar.gz", entries)
        with pytest.raises(BundleError):
            import_bundle(tar_path, isolated_paths, StoreKind.DESKTOP, dry_run=True)


def test_tarball_security_rejects_missing_or_invalid_manifest_and_tampering(
    tmp_path: Path,
    isolated_paths: StorePaths,
) -> None:
    no_manifest = _write_raw_tar(
        tmp_path / "no_manifest.tar.gz",
        [_file_member("conversations/a.db", b"data")],
    )
    with pytest.raises(BundleError, match="missing manifest.json"):
        import_bundle(no_manifest, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    bad_json = _write_raw_tar(
        tmp_path / "bad_json.tar.gz",
        [_file_member("manifest.json", b"{not valid json")],
    )
    with pytest.raises(BundleError, match="Failed to parse manifest.json"):
        import_bundle(bad_json, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    bad_ver = _write_raw_tar(
        tmp_path / "bad_ver.tar.gz",
        [_file_member("manifest.json", json.dumps({"version": 99}).encode("utf-8"))],
    )
    with pytest.raises(BundleError, match="Unsupported bundle version"):
        import_bundle(bad_ver, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    cid = "10000000-0000-4000-8000-000000000001"
    _seed_rich_session(isolated_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)
    good_bundle = tmp_path / "good.tar.gz"
    export_sessions(isolated_paths, StoreKind.CLI, output_path=good_bundle, session_ids={cid})

    tampered = tmp_path / "tampered.tar.gz"

    def _tamper_checksum(manifest: dict[str, Any], items: dict[str, bytes]) -> None:
        key = next(iter(manifest["files"]))
        items[key] = items[key] + b"X"

    _rewrite_bundle_manifest(good_bundle, tampered, _tamper_checksum)
    with pytest.raises(BundleError, match="SHA-256 checksum mismatch"):
        import_bundle(tampered, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    extra_file = tmp_path / "extra.tar.gz"

    def _add_extra(_manifest: dict[str, Any], items: dict[str, bytes]) -> None:
        items["sneaky.txt"] = b"unlisted"

    _rewrite_bundle_manifest(good_bundle, extra_file, _add_extra)
    with pytest.raises(BundleError, match="unverified files"):
        import_bundle(extra_file, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    corrupt_gz = tmp_path / "corrupt.tar.gz"
    corrupt_gz.write_bytes(b"not a gzip stream at all")
    with pytest.raises(BundleError):
        import_bundle(corrupt_gz, isolated_paths, StoreKind.DESKTOP, dry_run=True)

    with pytest.raises(BundleError, match="empty bundle stream"):
        import_bundle(
            "-",
            isolated_paths,
            StoreKind.DESKTOP,
            dry_run=True,
            input_stream=io.BytesIO(b""),
        )


def test_manifest_session_id_path_traversal_rejected(
    tmp_path: Path,
    isolated_paths: StorePaths,
) -> None:
    staging_parent = tmp_path / "staging_parent"
    staging_parent.mkdir()
    outside_db = staging_parent / "secret.db"
    outside_db.write_bytes(b"not-supposed-to-be-read")
    manifest = {
        "version": 1,
        "created_at": "2026-12-05T10:00:00Z",
        "source_host": "host-a",
        "source_store": "cli",
        "source_store_dir": "/home/alice/.gemini/antigravity-cli",
        "source_home": "/home/alice",
        "sessions": [
            {
                "root": {
                    "session_id": "../../../secret",
                    "store": "cli",
                    "title": "Evil",
                    "project_id": "default-cli-project",
                    "workspace_uris": [],
                    "source": 17,
                    "step_count": 1,
                },
                "subagents": [],
                "parent_edges": [],
                "workspace_uris": [],
            }
        ],
        "files": {},
    }
    conv_dir_info = tarfile.TarInfo(name="conversations")
    conv_dir_info.type = tarfile.DIRTYPE
    tar_path = _write_raw_tar(
        tmp_path / "evil_cid.tar.gz",
        [
            (conv_dir_info, None),
            _file_member("manifest.json", json.dumps(manifest).encode("utf-8")),
        ],
    )
    import tempfile as _tempfile

    orig_tempdir = _tempfile.TemporaryDirectory

    def _pinned_tempdir(*args: Any, **kwargs: Any) -> Any:
        kwargs["dir"] = str(staging_parent)
        return orig_tempdir(*args, **kwargs)

    with (
        patch("agy_sync.bundle.tempfile.TemporaryDirectory", side_effect=_pinned_tempdir),
        pytest.raises(BundleError),
    ):
        import_bundle(tar_path, isolated_paths, StoreKind.DESKTOP, dry_run=True)


def test_ssh_endpoint_and_command_quoting_security() -> None:
    assert parse_endpoint("local:cli").is_local
    assert parse_endpoint(":desktop").is_local
    ep = parse_endpoint("alice@h2.cluster.local:cli")
    assert not ep.is_local
    assert ep.host == "alice@h2.cluster.local"
    assert ep.store is StoreKind.CLI

    for bad in (
        "-oProxyCommand=id:cli",
        "-Jjump:desktop",
        "-h2:cli",
        "h2;id:cli",
        "h2$(id):cli",
        "h2`id`:cli",
        "h2|cat:cli",
        "h2 foo:cli",
        "h2:invalid",
        "local:other",
        "missingcolon",
    ):
        with pytest.raises(ValueError):
            parse_endpoint(bad)

    exp_cmd = build_remote_export_command(
        StoreKind.CLI,
        remote_bin="/opt/my bin/agy-sync",
        session_ids=["abc;rm -rf /"],
    )
    assert shlex.split(exp_cmd) == [
        "/opt/my bin/agy-sync",
        "export",
        "--from",
        "cli",
        "-s",
        "abc;rm -rf /",
        "-o",
        "-",
    ]

    imp_cmd = build_remote_import_command(
        StoreKind.DESKTOP,
        remote_bin="/opt/my bin/agy-sync",
        project_override="My Project;id",
        workspace_mappings=[("/home/a b", "/Users/c d")],
        as_new=True,
        force=True,
        live_rpc=True,
        apply=True,
        as_json=True,
    )
    assert shlex.split(imp_cmd) == [
        "/opt/my bin/agy-sync",
        "import",
        "-",
        "--to",
        "desktop",
        "--project",
        "My Project;id",
        "--map-workspace",
        "/home/a b=/Users/c d",
        "--as-new",
        "--force",
        "--live-rpc",
        "--apply",
        "--json",
    ]

    argv = build_ssh_argv("h2", exp_cmd)
    assert argv[:3] == ["ssh", "--", "h2"]
    assert "$HOME/.local/bin" in argv[3]
    assert argv[3].endswith(exp_cmd)


def test_cross_host_cross_os_rewrite_and_workspace_mapping(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "host_a")
    dst_paths = _make_store_paths(tmp_path / "host_b")

    root_cid = "20000000-0000-4000-8000-000000000001"
    sub_cid = "20000000-0000-4000-8000-000000000002"
    fake_src_store_dir = "/home/alice/.gemini/antigravity-cli"

    _seed_rich_session(
        src_paths.cli_dir,
        store=StoreKind.CLI,
        root_cid=root_cid,
        sub_cid=sub_cid,
        workspace_uri="file:///home/alice/repo",
        source_store_dir_override=fake_src_store_dir,
    )
    src_before = snapshot_tree(src_paths.cli_dir)

    write_project_json(
        dst_paths.config_dir,
        "target-proj.json",
        {
            "id": "bob-proj-id",
            "name": "BobRepo",
            "projectResources": {"resources": [{"folderUri": "file:///Users/bob/work/repo"}]},
        },
    )

    raw_bundle = tmp_path / "raw_export.tar.gz"
    with patch("agy_sync.bundle.socket.gethostname", return_value="host-a"):
        exp_res = export_sessions(
            src_paths,
            StoreKind.CLI,
            output_path=raw_bundle,
            session_ids={root_cid},
        )
    assert exp_res.session_count == 1
    assert exp_res.total_nodes == 2
    assert snapshot_tree(src_paths.cli_dir) == src_before

    cross_bundle = tmp_path / "cross_host.tar.gz"

    def _set_source_dir(manifest: dict[str, Any], _items: dict[str, bytes]) -> None:
        manifest["source_store_dir"] = fake_src_store_dir

    _rewrite_bundle_manifest(raw_bundle, cross_bundle, _set_source_dir)

    ws_map = [parse_workspace_mapping("/home/alice/repo=/Users/bob/work/repo")]
    assert remap_workspace_uris(["file:///home/alice/repo/sub"], ws_map) == (
        "file:///Users/bob/work/repo/sub",
    )

    dst_before = snapshot_tree(dst_paths.app_dir)
    dry_res = import_bundle(
        cross_bundle,
        dst_paths,
        StoreKind.DESKTOP,
        workspace_mappings=ws_map,
        dry_run=True,
    )
    assert dry_res.dry_run is True
    assert dry_res.plan.create_count == 1
    assert dry_res.plan.actions[0].target_project_id == "bob-proj-id"
    assert snapshot_tree(dst_paths.app_dir) == dst_before
    assert not dst_paths.resolved_state_file().exists()

    apply_res = import_bundle(
        cross_bundle,
        dst_paths,
        StoreKind.DESKTOP,
        workspace_mappings=ws_map,
        dry_run=False,
    )
    assert apply_res.succeeded
    assert apply_res.applied_count == 1
    assert snapshot_tree(src_paths.cli_dir) == src_before

    dst_root_cid = import_cid("host-a", StoreKind.DESKTOP, root_cid)
    dst_sub_cid = import_cid("host-a", StoreKind.DESKTOP, sub_cid)
    dst_posix = dst_paths.app_dir.resolve().as_posix()

    for cid in (dst_root_cid, dst_sub_cid):
        db_path = dst_paths.app_dir / "conversations" / f"{cid}.db"
        assert db_path.is_file()
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
            meta_row = conn.execute(
                "SELECT cascade_id, source FROM trajectory_meta"
            ).fetchone()
            assert meta_row == (cid, 1)

            meta_blob = conn.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
            ).fetchone()[0]
            assert b"file:///Users/bob/work/repo" in meta_blob
            assert b"/home/alice/repo" not in meta_blob
            parse_fields(meta_blob)

            payload = conn.execute(
                "SELECT step_payload FROM steps WHERE idx=0"
            ).fetchone()[0]
            assert f"{dst_posix}/brain/{dst_root_cid}/plan.md".encode() in payload
            assert b"file:///Users/bob/work/repo" in payload
            assert b"/home/alice/.gemini/antigravity-cli" not in payload
            parse_fields(payload)

            if cid == dst_root_cid:
                gen_data = conn.execute(
                    "SELECT data FROM gen_metadata WHERE idx=0"
                ).fetchone()[0]
                assert f"file://{dst_posix}/brain/{dst_root_cid}/notes.md".encode() in gen_data
                parse_fields(gen_data)
        finally:
            conn.close()

    ann_text = (dst_paths.app_dir / "annotations" / f"{dst_root_cid}.pbtxt").read_text(
        encoding="utf-8"
    )
    assert f"{dst_posix}/brain/{dst_root_cid}/plan.md" in ann_text
    assert fake_src_store_dir not in ann_text

    swarm_dir = dst_paths.app_dir / "brain" / dst_root_cid / ".system_generated" / "swarm"
    swarm_json = json.loads((swarm_dir / "swarm.json").read_text(encoding="utf-8"))
    assert swarm_json["swarm_id"] == dst_root_cid
    members_json = json.loads((swarm_dir / "members.json").read_text(encoding="utf-8"))
    assert members_json["members"]["coordinator"]["conversation_id"] == dst_root_cid
    assert members_json["members"]["worker"]["conversation_id"] == dst_sub_cid
    board_text = (swarm_dir / "board.jsonl").read_text(encoding="utf-8")
    assert f"{dst_posix}/brain/{dst_root_cid}/plan.md" in board_text
    assert "file:///Users/bob/work/repo" in board_text

    sum_conn = sqlite3.connect(str(dst_paths.app_dir / "conversation_summaries.db"))
    try:
        row = sum_conn.execute(
            "SELECT project_id, workspace_uris, raw_summary FROM conversation_summaries "
            "WHERE conversation_id=?",
            (dst_root_cid,),
        ).fetchone()
        assert row is not None
        assert row[0] == "bob-proj-id"
        assert json.loads(row[1]) == ["file:///Users/bob/work/repo"]
        assert b"file:///Users/bob/work/repo" in row[2]
        assert b"/home/alice/repo" not in row[2]
        parse_fields(row[2])
    finally:
        sum_conn.close()

    cli_import_res = import_bundle(
        cross_bundle,
        dst_paths,
        StoreKind.CLI,
        workspace_mappings=ws_map,
        dry_run=False,
    )
    assert cli_import_res.succeeded
    dst_cli_cid = import_cid("host-a", StoreKind.CLI, root_cid)
    conn = sqlite3.connect(str(dst_paths.cli_dir / "conversations" / f"{dst_cli_cid}.db"))
    try:
        assert conn.execute("SELECT source FROM trajectory_meta").fetchone()[0] == 17
    finally:
        conn.close()


def test_idempotent_reimport_lifecycle_and_as_new(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "src")
    dst_paths = _make_store_paths(tmp_path / "dst")
    cid = "30000000-0000-4000-8000-000000000001"

    _seed_rich_session(
        src_paths.cli_dir,
        store=StoreKind.CLI,
        root_cid=cid,
        step_count=3,
        last_modified_time="2026-12-05 10:00:00.000000+00:00",
    )
    bundle_v1 = tmp_path / "v1.tar.gz"
    with patch("agy_sync.bundle.socket.gethostname", return_value="host-a"):
        export_sessions(src_paths, StoreKind.CLI, output_path=bundle_v1, session_ids={cid})

    r1 = import_bundle(bundle_v1, dst_paths, StoreKind.DESKTOP, dry_run=False)
    assert r1.succeeded
    assert r1.plan.actions[0].kind is ActionKind.CREATE
    dst_cid = r1.plan.actions[0].target_session_id

    r2 = import_bundle(bundle_v1, dst_paths, StoreKind.DESKTOP, dry_run=True)
    assert r2.plan.actions[0].kind is ActionKind.UP_TO_DATE

    _seed_rich_session(
        src_paths.cli_dir,
        store=StoreKind.CLI,
        root_cid=cid,
        step_count=5,
        last_modified_time="2026-12-05 11:00:00.000000+00:00",
    )
    bundle_v2 = tmp_path / "v2.tar.gz"
    with patch("agy_sync.bundle.socket.gethostname", return_value="host-a"):
        export_sessions(src_paths, StoreKind.CLI, output_path=bundle_v2, session_ids={cid})

    r3 = import_bundle(bundle_v2, dst_paths, StoreKind.DESKTOP, dry_run=False)
    assert r3.succeeded
    assert r3.plan.actions[0].kind is ActionKind.UPDATE
    backups = list(dst_paths.resolved_backup_dir().rglob(f"{dst_cid}.db"))
    assert len(backups) == 1

    dst_sum = sqlite3.connect(str(dst_paths.app_dir / "conversation_summaries.db"))
    try:
        dst_sum.execute(
            "UPDATE conversation_summaries SET step_count = 8, "
            "last_modified_time = '2026-12-05 12:00:00.000000+00:00' "
            "WHERE conversation_id = ?",
            (dst_cid,),
        )
        dst_sum.commit()
    finally:
        dst_sum.close()

    _seed_rich_session(
        src_paths.cli_dir,
        store=StoreKind.CLI,
        root_cid=cid,
        step_count=7,
        last_modified_time="2026-12-05 12:30:00.000000+00:00",
    )
    bundle_v3 = tmp_path / "v3.tar.gz"
    with patch("agy_sync.bundle.socket.gethostname", return_value="host-a"):
        export_sessions(src_paths, StoreKind.CLI, output_path=bundle_v3, session_ids={cid})

    r4 = import_bundle(bundle_v3, dst_paths, StoreKind.DESKTOP, dry_run=True)
    assert r4.plan.actions[0].kind is ActionKind.CONFLICT

    r5 = import_bundle(bundle_v3, dst_paths, StoreKind.DESKTOP, force=True, dry_run=False)
    assert r5.succeeded
    assert r5.plan.actions[0].kind is ActionKind.UPDATE

    ledger_before = dst_paths.resolved_state_file().read_text(encoding="utf-8")
    r_new = import_bundle(bundle_v3, dst_paths, StoreKind.DESKTOP, as_new=True, dry_run=False)
    assert r_new.succeeded
    assert r_new.plan.actions[0].kind is ActionKind.CREATE
    assert r_new.plan.actions[0].is_clone is True
    clone_cid = r_new.plan.actions[0].target_session_id
    assert clone_cid != cid
    assert clone_cid != dst_cid
    assert uuid.UUID(clone_cid).version == 4
    assert dst_paths.resolved_state_file().read_text(encoding="utf-8") == ledger_before

    conn = sqlite3.connect(str(dst_paths.app_dir / "conversations" / f"{clone_cid}.db"))
    try:
        traj_id = conn.execute("SELECT trajectory_id FROM trajectory_meta").fetchone()[0]
        assert traj_id != "traj-root-001"
        assert uuid.UUID(traj_id).version == 4
    finally:
        conn.close()


def test_import_daemon_guardrails_live_rpc_and_allow_live(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "src")
    dst_paths = _make_store_paths(tmp_path / "dst")
    cid = "40000000-0000-4000-8000-000000000001"

    _seed_rich_session(src_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)
    bundle_path = tmp_path / "daemon.tar.gz"
    export_sessions(src_paths, StoreKind.CLI, output_path=bundle_path, session_ids={cid})

    desktop_daemon = DaemonInfo(
        store=StoreKind.DESKTOP,
        hub_file=tmp_path / "desktop.hub",
        pid=99999,
        alive=True,
        https_port=44321,
        csrf_token="tok",
    )
    cli_daemon = DaemonInfo(
        store=StoreKind.CLI,
        hub_file=tmp_path / "cli.hub",
        pid=99998,
        alive=True,
        https_port=44323,
        csrf_token="tok2",
    )

    dst_app_before = snapshot_tree(dst_paths.app_dir)
    with patch(
        "agy_sync.bundle.detect_daemons",
        return_value=DaemonStatus(desktop_daemons=(desktop_daemon,)),
    ):
        blocked = import_bundle(bundle_path, dst_paths, StoreKind.DESKTOP, dry_run=False)
        assert not blocked.succeeded
        assert blocked.blocked_reason is not None
        assert "--live-rpc" in blocked.blocked_reason
        assert snapshot_tree(dst_paths.app_dir) == dst_app_before

        with patch("agy_sync.bundle._register_via_live_rpc") as mock_rpc:
            live_ok = import_bundle(
                bundle_path,
                dst_paths,
                StoreKind.DESKTOP,
                dry_run=False,
                live_rpc=True,
            )
            assert live_ok.succeeded
            assert live_ok.applied_count == 1
            mock_rpc.assert_called_once()

    dst_cli_before = snapshot_tree(dst_paths.cli_dir)
    with patch(
        "agy_sync.bundle.detect_daemons",
        return_value=DaemonStatus(cli_daemons=(cli_daemon,)),
    ):
        blocked_cli = import_bundle(bundle_path, dst_paths, StoreKind.CLI, dry_run=False)
        assert not blocked_cli.succeeded
        assert blocked_cli.blocked_reason is not None
        assert "--allow-live" in blocked_cli.blocked_reason
        assert snapshot_tree(dst_paths.cli_dir) == dst_cli_before

        allow_ok = import_bundle(
            bundle_path,
            dst_paths,
            StoreKind.CLI,
            dry_run=False,
            allow_live=True,
        )
        assert allow_ok.succeeded
        assert allow_ok.applied_count == 1


def test_export_stdout_streaming_keeps_stdout_pure(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cid = "50000000-0000-4000-8000-000000000001"
    _seed_rich_session(isolated_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)

    raw_buf = io.BytesIO()
    res = export_sessions(
        isolated_paths,
        StoreKind.CLI,
        output_path="-",
        session_ids={cid},
        output_stream=raw_buf,
    )
    assert res.output_path == "-"
    assert res.bytes_written == len(raw_buf.getvalue())

    raw_buf.seek(0)
    with tarfile.open(fileobj=raw_buf, mode="r:gz") as tf:
        names = set(tf.getnames())
        assert "manifest.json" in names
        assert f"conversations/{cid}.db" in names

    cli_buf = io.BytesIO()

    class _FakeStdout:
        def __init__(self, buf: io.BytesIO) -> None:
            self.buffer = buf

        def write(self, _s: str) -> int:
            raise AssertionError("CLI export -o - must never write text to sys.stdout")

        def flush(self) -> None:
            self.buffer.flush()

    fake_stdout = _FakeStdout(cli_buf)
    with patch("agy_sync.bundle.sys.stdout", fake_stdout), patch(
        "agy_sync.cli.sys.stdout", fake_stdout
    ):
        rc = main(
            [
                "export",
                "--from",
                "cli",
                "-s",
                cid,
                "-o",
                "-",
                *_path_args(isolated_paths),
            ]
        )
    assert rc == 0
    captured = capsys.readouterr()
    assert "Exported 1 session(s)" in captured.err
    cli_buf.seek(0)
    with tarfile.open(fileobj=cli_buf, mode="r:gz") as tf:
        assert "manifest.json" in tf.getnames()


def test_transfer_local_to_local_dry_run_and_apply(
    isolated_paths: StorePaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cid = "60000000-0000-4000-8000-000000000001"
    _seed_rich_session(isolated_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)
    app_before = snapshot_tree(isolated_paths.app_dir)

    rc_dry = main(
        [
            "transfer",
            "--from",
            "local:cli",
            "--to",
            "local:desktop",
            "-s",
            cid,
            "--json",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_dry == 0
    dry_json = json.loads(capsys.readouterr().out)
    assert dry_json["dry_run"] is True
    assert dry_json["plan"]["summary"]["create"] == 1
    assert snapshot_tree(isolated_paths.app_dir) == app_before

    rc_apply = main(
        [
            "transfer",
            "--from",
            "local:cli",
            "--to",
            "local:desktop",
            "-s",
            cid,
            "--apply",
            "--json",
            *_path_args(isolated_paths),
        ]
    )
    assert rc_apply == 0
    apply_json = json.loads(capsys.readouterr().out)
    assert apply_json["dry_run"] is False
    assert apply_json["applied_count"] == 1
    assert apply_json["succeeded"] is True


class _FakePopen:
    """Minimal subprocess.Popen mock supporting streaming pipes and communicate()."""

    def __init__(
        self,
        argv: list[str],
        *,
        returncode: int = 0,
        stdout_bytes: bytes = b"",
        stderr_bytes: bytes = b"",
        broken_pipe_stdin: bool = False,
    ) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stdout_closed = False
        self.terminated = False
        self.stdin_captured = bytearray()

        if broken_pipe_stdin:
            self.stdin: Any = self._BrokenPipeWriter()
        else:
            self.stdin = self._CaptureWriter(self.stdin_captured)

        self.stdout: Any = self._TrackableReader(stdout_bytes, self)
        self.stderr: Any = io.BytesIO(stderr_bytes)

    class _CaptureWriter:
        def __init__(self, target: bytearray) -> None:
            self._target = target
            self.closed = False

        def write(self, data: bytes | bytearray | memoryview) -> int:
            chunk = bytes(data)
            self._target.extend(chunk)
            return len(chunk)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    class _BrokenPipeWriter:
        def write(self, _data: bytes | bytearray | memoryview) -> int:
            raise BrokenPipeError("broken pipe")

        def flush(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _TrackableReader(io.BytesIO):
        def __init__(self, data: bytes, owner: _FakePopen) -> None:
            super().__init__(data)
            self._owner = owner

        def close(self) -> None:
            self._owner.stdout_closed = True
            super().close()

    def wait(self) -> int:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def communicate(self) -> tuple[bytes, bytes]:
        return self.stdout.read(), self.stderr.read()


def test_transfer_local_to_remote_mocked_popen(isolated_paths: StorePaths) -> None:
    cid = "70000000-0000-4000-8000-000000000001"
    _seed_rich_session(isolated_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)

    captured_calls: list[list[str]] = []
    fake_consumer = _FakePopen(
        [],
        returncode=0,
        stdout_bytes=b"Imported: 1 succeeded, 0 failed.\n",
    )

    def _fake_popen(argv: list[str], **_kwargs: Any) -> _FakePopen:
        captured_calls.append(argv)
        fake_consumer.argv = argv
        return fake_consumer

    with patch("agy_sync.transfer.subprocess.Popen", side_effect=_fake_popen):
        res = transfer_sessions(
            parse_endpoint("local:cli"),
            parse_endpoint("h2:desktop"),
            paths=isolated_paths,
            session_ids=[cid],
            workspace_mappings=[("/old", "/new")],
            dry_run=False,
        )

    assert res.succeeded
    assert len(captured_calls) == 1
    assert captured_calls[0][:3] == ["ssh", "--", "h2"]
    remote_tokens = shlex.split(captured_calls[0][3])
    assert "--apply" in remote_tokens
    assert "--map-workspace" in remote_tokens
    assert "/old=/new" in remote_tokens
    with tarfile.open(fileobj=io.BytesIO(bytes(fake_consumer.stdin_captured)), mode="r:gz") as tf:
        assert "manifest.json" in tf.getnames()

    missing_consumer = _FakePopen(
        [],
        returncode=127,
        stderr_bytes=b"bash: agy-sync: command not found\n",
        broken_pipe_stdin=True,
    )
    with patch("agy_sync.transfer.subprocess.Popen", return_value=missing_consumer):
        err_res = transfer_sessions(
            parse_endpoint("local:cli"),
            parse_endpoint("h2:desktop"),
            paths=isolated_paths,
            session_ids=[cid],
            dry_run=True,
        )
    assert not err_res.succeeded
    assert err_res.returncode == 127
    assert err_res.error is not None
    assert "--remote-bin" in err_res.error
    assert "uv tool install" in err_res.error


def test_transfer_remote_to_local_mocked_popen(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "remote_sim")
    dst_paths = _make_store_paths(tmp_path / "local_dst")
    cid = "80000000-0000-4000-8000-000000000001"
    _seed_rich_session(src_paths.cli_dir, store=StoreKind.CLI, root_cid=cid)

    bundle_buf = io.BytesIO()
    with patch("agy_sync.bundle.socket.gethostname", return_value="h2"):
        export_sessions(
            src_paths,
            StoreKind.CLI,
            output_path="-",
            session_ids={cid},
            output_stream=bundle_buf,
        )
    bundle_bytes = bundle_buf.getvalue()

    captured_calls: list[list[str]] = []

    def _fake_popen(argv: list[str], **_kwargs: Any) -> _FakePopen:
        captured_calls.append(argv)
        return _FakePopen(argv, returncode=0, stdout_bytes=bundle_bytes)

    with patch("agy_sync.transfer.subprocess.Popen", side_effect=_fake_popen):
        res = transfer_sessions(
            parse_endpoint("h2:cli"),
            parse_endpoint("local:desktop"),
            paths=dst_paths,
            session_ids=[cid],
            dry_run=False,
        )

    assert res.succeeded
    assert res.import_result is not None
    assert res.import_result.applied_count == 1
    assert captured_calls[0][:3] == ["ssh", "--", "h2"]
    assert "-o" in shlex.split(captured_calls[0][3])

    missing_prod = _FakePopen(
        [],
        returncode=127,
        stdout_bytes=b"",
        stderr_bytes=b"bash: agy-sync: command not found\n",
    )
    with patch("agy_sync.transfer.subprocess.Popen", return_value=missing_prod):
        err_res = transfer_sessions(
            parse_endpoint("h2:cli"),
            parse_endpoint("local:desktop"),
            paths=dst_paths,
            session_ids=[cid],
            dry_run=True,
        )
    assert not err_res.succeeded
    assert err_res.returncode == 127
    assert err_res.error is not None
    assert "--remote-bin" in err_res.error


def test_transfer_remote_to_remote_mocked_popen(isolated_paths: StorePaths) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    prod = _FakePopen([], returncode=0, stdout_bytes=b"stream", stderr_bytes=b"exported\n")
    cons = _FakePopen([], returncode=0, stdout_bytes=b"imported ok\n", stderr_bytes=b"")

    def _fake_popen(argv: list[str], **kwargs: Any) -> _FakePopen:
        calls.append((argv, kwargs))
        return prod if len(calls) == 1 else cons

    with patch("agy_sync.transfer.subprocess.Popen", side_effect=_fake_popen):
        res = transfer_sessions(
            parse_endpoint("h1:cli"),
            parse_endpoint("h2:desktop"),
            paths=isolated_paths,
            export_all=True,
            dry_run=True,
        )

    assert res.succeeded
    assert res.stdout == "imported ok\n"
    assert len(calls) == 2
    assert calls[0][0][:3] == ["ssh", "--", "h1"]
    assert calls[1][0][:3] == ["ssh", "--", "h2"]
    assert calls[1][1]["stdin"] is prod.stdout
    assert prod.stdout_closed is True

    calls.clear()
    prod_fail = _FakePopen([], returncode=127, stderr_bytes=b"agy-sync: command not found\n")
    cons_fail = _FakePopen([], returncode=2, stderr_bytes=b"empty stdin\n")

    def _fake_popen_fail(argv: list[str], **kwargs: Any) -> _FakePopen:
        calls.append((argv, kwargs))
        return prod_fail if len(calls) == 1 else cons_fail

    with patch("agy_sync.transfer.subprocess.Popen", side_effect=_fake_popen_fail):
        err_res = transfer_sessions(
            parse_endpoint("h1:cli"),
            parse_endpoint("h2:desktop"),
            paths=isolated_paths,
            export_all=True,
            dry_run=True,
        )
    assert not err_res.succeeded
    assert err_res.returncode == 127
    assert err_res.error is not None
    assert "h1" in err_res.error
    assert "--remote-bin" in err_res.error


def test_build_import_replacements_includes_brain_and_workspace(tmp_path: Path) -> None:
    dst_dir = tmp_path / "antigravity"
    dst_dir.mkdir()
    repl = build_import_replacements(
        {"old-cid": "new-cid"},
        "/home/alice/.gemini/antigravity-cli",
        dst_dir,
        [("/home/alice/repo", "/Users/bob/repo")],
    )
    dst_posix = dst_dir.resolve().as_posix()
    assert repl[b"/home/alice/.gemini/antigravity-cli/brain/old-cid"] == (
        f"{dst_posix}/brain/new-cid".encode()
    )
    assert repl[b"file:///home/alice/repo"] == b"file:///Users/bob/repo"
    assert repl[b"/home/alice/repo"] == b"/Users/bob/repo"


def test_manifest_only_fast_dry_run_bundle_and_apply_guard(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "src")
    dst_paths = _make_store_paths(tmp_path / "dst")
    root_cid = "80000000-0000-4000-8000-000000000001"
    _seed_rich_session(src_paths.cli_dir, store=StoreKind.CLI, root_cid=root_cid)

    bundle_path = tmp_path / "manifest_only.tar.gz"
    exp = export_sessions(
        src_paths,
        StoreKind.CLI,
        output_path=bundle_path,
        session_ids={root_cid},
        manifest_only=True,
    )
    assert exp.session_count == 1
    assert exp.file_count == 0
    assert bundle_path.stat().st_size < 10_000

    dry = import_bundle(bundle_path, dst_paths, StoreKind.DESKTOP, dry_run=True)
    assert dry.succeeded is True
    assert dry.plan.create_count == 1
    assert dry.plan.actions[0].source_session_id == root_cid

    with pytest.raises(BundleError, match="manifest-only"):
        import_bundle(bundle_path, dst_paths, StoreKind.DESKTOP, dry_run=False)

    cmd_dry = build_remote_export_command(
        StoreKind.DESKTOP,
        session_ids=[root_cid],
        manifest_only=True,
    )
    assert "--manifest-only" in shlex.split(cmd_dry)


def test_export_and_transfer_no_subagents_option(tmp_path: Path) -> None:
    src_paths = _make_store_paths(tmp_path / "src_nosub")
    dst_paths = _make_store_paths(tmp_path / "dst_nosub")
    root_cid = "81000000-0000-4000-8000-000000000001"
    sub_cid = "81000000-0000-4000-8000-000000000002"
    _seed_rich_session(
        src_paths.cli_dir,
        store=StoreKind.CLI,
        root_cid=root_cid,
        sub_cid=sub_cid,
        title="Root Only Export",
    )

    bundle_path = tmp_path / "root_only.tar.gz"
    exp = export_sessions(
        src_paths,
        StoreKind.CLI,
        output_path=bundle_path,
        session_ids={root_cid},
        include_subagents=False,
    )
    assert exp.session_count == 1
    assert exp.total_nodes == 1

    res = import_bundle(bundle_path, dst_paths, StoreKind.DESKTOP, dry_run=False)
    assert res.succeeded is True
    assert res.applied_count == 1
    assert len(res.plan.actions[0].source_tree.descendants) == 0

    cmd = build_remote_export_command(
        StoreKind.DESKTOP,
        session_ids=[root_cid],
        include_subagents=False,
    )
    assert "--no-subagents" in shlex.split(cmd)
