"""Tests for project discovery and strict segment-boundary longest-prefix matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from agy_sync.discovery import (
    discover_projects,
    file_uri_to_path,
    is_path_within,
    resolve_desktop_project,
)
from tests.conftest import write_project_json


def test_file_uri_to_path_handles_posix_encoded_and_raw() -> None:
    assert file_uri_to_path("file:///Users/alice/my%20repo") == Path("/Users/alice/my repo")
    assert file_uri_to_path("/Users/alice/repo") == Path("/Users/alice/repo")
    assert file_uri_to_path("https://example.com/repo") is None
    assert file_uri_to_path("") is None


def test_is_path_within_strict_segment_boundary() -> None:
    assert is_path_within(Path("/a/app"), Path("/a/app")) is True
    assert is_path_within(Path("/a/app/sub/dir"), Path("/a/app")) is True
    assert is_path_within(Path("/a/app2"), Path("/a/app")) is False
    assert is_path_within(Path("/a/app2/sub"), Path("/a/app")) is False
    assert is_path_within(Path("/Users/alice/dev"), Path("/")) is True


def test_discover_projects_all_schemas(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    write_project_json(
        config_dir,
        "proj-direct.json",
        {
            "id": "proj-direct",
            "name": "Direct Folder",
            "projectResources": {"resources": [{"folderUri": "file:///a/app"}]},
        },
    )
    write_project_json(
        config_dir,
        "proj-git.json",
        {
            "id": "proj-git",
            "name": "Git Repo",
            "projectResources": {
                "resources": [{"gitFolder": {"folderUri": "file:///a/app/service"}}]
            },
        },
    )
    write_project_json(
        config_dir,
        "proj-sidecar.json",
        {
            "id": "proj-sidecar",
            "name": "Sidecar Board",
            "projectResources": {},
            "sidecar": {"sidecarId": "swarm/board"},
        },
    )
    write_project_json(
        config_dir,
        "default-cli-project.json",
        {"id": "default-cli-project", "name": "CLI Project", "projectResources": {}},
    )
    write_project_json(
        config_dir,
        "outside-of-project.json",
        {"id": "outside-of-project", "name": "Outside", "projectResources": {}},
    )
    (config_dir / "projects" / "broken.json").write_text("{not valid json", encoding="utf-8")

    projects = {p.project_id: p for p in discover_projects(config_dir)}
    assert set(projects.keys()) == {
        "proj-direct",
        "proj-git",
        "proj-sidecar",
        "default-cli-project",
        "outside-of-project",
    }

    assert projects["proj-direct"].workspace_path == Path("/a/app")
    assert projects["proj-direct"].raw_source == "folderUri"
    assert projects["proj-direct"].is_sentinel is False
    assert projects["proj-direct"].is_sidecar is False

    assert projects["proj-git"].workspace_path == Path("/a/app/service")
    assert projects["proj-git"].raw_source == "gitFolder.folderUri"

    assert projects["proj-sidecar"].is_sidecar is True
    assert projects["proj-sidecar"].workspace_path is None

    assert projects["default-cli-project"].is_sentinel is True
    assert projects["outside-of-project"].is_sentinel is True


def test_resolve_desktop_project_longest_prefix_and_segment_boundary(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    write_project_json(
        config_dir,
        "p-root.json",
        {
            "id": "p-root",
            "name": "App Root",
            "projectResources": {"resources": [{"folderUri": "file:///a/app"}]},
        },
    )
    write_project_json(
        config_dir,
        "p-nested.json",
        {
            "id": "p-nested",
            "name": "App Nested",
            "projectResources": {
                "resources": [{"gitFolder": {"folderUri": "file:///a/app/nested"}}]
            },
        },
    )
    write_project_json(
        config_dir,
        "outside-of-project.json",
        {"id": "outside-of-project", "name": "Outside of Project", "projectResources": {}},
    )
    projects = discover_projects(config_dir)

    pid, name, uri = resolve_desktop_project(("file:///a/app/nested/deep",), projects)
    assert (pid, name, uri) == ("p-nested", "App Nested", "file:///a/app/nested")

    pid, name, uri = resolve_desktop_project(("file:///a/app/other",), projects)
    assert (pid, name, uri) == ("p-root", "App Root", "file:///a/app")

    pid, _, _ = resolve_desktop_project(("file:///a/app2/sub",), projects)
    assert pid == "outside-of-project"

    pid, name, _ = resolve_desktop_project((), projects, override="App Root")
    assert (pid, name) == ("p-root", "App Root")

    with pytest.raises(ValueError, match="Unknown Desktop project"):
        resolve_desktop_project((), projects, override="does-not-exist")
