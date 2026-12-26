import subprocess
from pathlib import Path
from unittest.mock import patch

from github_org_sync.models.repository import Repository
from github_org_sync.utils.process import run_process


def clone_fixture(root: Path, folder: str, origin: str) -> Path:
    path = root / folder
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    run_process(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    return path


def test_read_only_identity_preview(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import RemoteIdentity, inspect_workspace_identity

    old = clone_fixture(tmp_path, "old", "git@github.com:org/old.git")
    new = clone_fixture(tmp_path, "new", "https://github.com/org/new.git")
    fork = clone_fixture(tmp_path, "fork", "https://github.com/other/new.git")
    (old / "dirty.txt").write_text("preserve")
    before = {p: p.read_bytes() for p in (old / ".git/config", new / ".git/config", fork / ".git/config")}
    remote = Repository("new", "https://github.com/org/new", "", github_id="R_new")
    lookups = {
        "org/old": RemoteIdentity("R_new", "org/new"),
        "org/new": RemoteIdentity("R_new", "org/new"),
        "other/new": RemoteIdentity("R_fork", "other/new"),
    }
    result = inspect_workspace_identity(tmp_path, [remote], lookups.get)
    rows = {r["folder"]: r for r in result["folders"]}
    assert rows["old"]["status"] == "POSSIBLE_RENAMED"
    assert rows["new"]["status"] == "MATCHING_ORIGIN"
    assert rows["fork"]["status"] == "NOT_IN_LIST"
    assert rows["new"]["possible_duplicate"] is True
    assert rows["old"]["possible_duplicate"] is True
    assert rows["fork"]["possible_duplicate"] is False
    assert result["requires_attention"] is True
    assert {p: p.read_bytes() for p in before} == before
    assert (old / "dirty.txt").read_text() == "preserve"


def test_reused_name_and_missing_id(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import RemoteIdentity, inspect_workspace_identity

    clone_fixture(tmp_path, "new", "git@github.com:org/old.git")
    clone_fixture(tmp_path, "unknown", "git@github.com:org/missing.git")
    remote = Repository("new", "https://github.com/org/new", "", github_id="R_new")
    result = inspect_workspace_identity(
        tmp_path, [remote], lambda name: RemoteIdentity("R_reused", "org/old") if name == "org/old" else None
    )
    rows = {r["folder"]: r for r in result["folders"]}
    assert rows["new"]["status"] == "IDENTITY_CONFLICT"
    assert rows["unknown"]["status"] == "UNKNOWN"
    assert not rows["new"]["possible_duplicate"]


def test_list_keeps_identity() -> None:
    from github_org_sync.services.github_service import GitHubService

    with patch("github_org_sync.services.github_service.run_process") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = '[{"name":"new","id":"R_new","url":"https://github.com/org/new"}]'
        service = GitHubService()
        service.gh_path = "gh"
        assert service.list_repositories("org")[0].github_id == "R_new"
        assert "id" in run.call_args.args[0][-1].split(",")


def test_linked_worktree_not_duplicate(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import inspect_workspace_identity

    base = clone_fixture(tmp_path, "new", "https://github.com/org/new.git")
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "test",
        ],
        cwd=base,
        check=True,
    )
    subprocess.run(["git", "worktree", "add", "-b", "other", str(tmp_path / "linked")], cwd=base, check=True)
    remote = Repository("new", "https://github.com/org/new", "", github_id="R_new")
    report = inspect_workspace_identity(tmp_path, [remote], lambda _: None)
    rows = {r["folder"]: r for r in report["folders"]}
    assert rows["linked"]["linked_worktree"]
    assert rows["linked"]["status"] == "LINKED_WORKTREE"
    assert not report["requires_attention"]
    assert rows["new"]["status"] == "MATCHING_ORIGIN"
    assert not any(row["possible_duplicate"] for row in rows.values())


def test_outside_workspace_pointer_and_symlink_not_read(tmp_path: Path) -> None:
    import pytest

    from github_org_sync.services.repository_identity import inspect_workspace_identity

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = clone_fixture(tmp_path, "outside", "https://github.com/org/private.git")
    linked = workspace / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {outside / '.git'}\n")
    try:
        (workspace / "alias").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with patch("github_org_sync.services.repository_identity.run_process") as run:
        result = inspect_workspace_identity(workspace, [], lambda _: None)
    run.assert_not_called()
    assert {r["status"] for r in result["folders"]} == {"UNKNOWN"}
    assert all(r["origin"] is None for r in result["folders"])


def test_rest_lookup_uses_canonical_name_and_handles_failures() -> None:
    from github_org_sync.services.github_service import GitHubService
    from github_org_sync.services.repository_identity import RemoteIdentity

    service = GitHubService()
    service.gh_path = "gh"
    with patch("github_org_sync.services.github_service.run_process") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = '{"node_id":"R_new","full_name":"other/new"}'
        assert service.resolve_repository_identity("org/old") == RemoteIdentity("R_new", "other/new")
        run.assert_called_once_with(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                "--method",
                "GET",
                "repos/org/old",
                "--jq",
                "{node_id, full_name}",
            ]
        )
        run.reset_mock()
        assert service.resolve_repository_identity("../evil") is None
        run.assert_not_called()
        run.return_value.returncode = 1
        assert service.resolve_repository_identity("org/private") is None
        run.return_value.returncode = 0
        run.return_value.stdout = "not json"
        assert service.resolve_repository_identity("org/private") is None


def test_cli_identity_report(tmp_path: Path, capsys) -> None:
    import json

    from github_org_sync.cli import main
    from github_org_sync.services.github_service import GitHubService
    from github_org_sync.services.repository_identity import RemoteIdentity

    clone_fixture(tmp_path, "old", "git@github.com:org/old.git")
    repo = Repository("new", "https://github.com/org/new", "", github_id="R_new")
    with (
        patch.object(GitHubService, "check_cli_installed", return_value="gh"),
        patch.object(GitHubService, "check_auth_status", return_value="test"),
        patch.object(GitHubService, "list_repositories", return_value=[repo]),
        patch.object(GitHubService, "resolve_repository_identity", return_value=RemoteIdentity("R_new", "org/new")),
    ):
        result = main(["identity", "--org", "org", "--workspace", str(tmp_path), "--json"])
    output = json.loads(capsys.readouterr().out)
    assert result == 2
    assert output["data"]["folders"][0]["status"] == "POSSIBLE_RENAMED"
    assert output["data"]["historical_identity_verified"] is False


def test_unknown_identity_and_non_github_origins(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import inspect_workspace_identity

    clone_fixture(tmp_path, "same", "https://github.com/org/same.git")
    clone_fixture(tmp_path, "custom", "https://github.com:123/org/same.git")
    clone_fixture(tmp_path, "external", "https://example.invalid/org/same.git")
    (tmp_path / "new").mkdir()
    with patch("github_org_sync.services.repository_identity.run_process", wraps=run_process):
        lookup = lambda _: None  # noqa: E731
        report = inspect_workspace_identity(
            tmp_path,
            [
                Repository("same", "https://github.com/org/same", ""),
                Repository("new", "https://github.com/org/new", "", github_id="R_new"),
            ],
            lookup,
        )
    rows = {r["folder"]: r for r in report["folders"]}
    assert rows["same"]["status"] == "UNKNOWN"
    assert rows["new"]["status"] == "IDENTITY_CONFLICT"
    assert rows["custom"]["origin"] is None
    assert rows["external"]["origin"] is None
    assert report["catalog_may_be_incomplete"]
    assert report["unmatched_repositories"] == ["org/new"]


def test_mismatched_id_format_is_unknown_not_conflict(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import RemoteIdentity, inspect_workspace_identity

    clone_fixture(tmp_path, "new", "git@github.com:org/old.git")
    repos = [Repository("new", "https://github.com/org/new", "", github_id="R_new")]
    report = inspect_workspace_identity(tmp_path, repos, lambda _: RemoteIdentity("legacy-id", "org/new"))
    assert report["folders"][0]["status"] == "UNKNOWN"
    assert report["requires_attention"]


def test_catalog_changed_during_lookup_is_unknown(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import RemoteIdentity, inspect_workspace_identity

    clone_fixture(tmp_path, "old", "git@github.com:org/old.git")
    repos = [Repository("new", "https://github.com/org/new", "", github_id="R_new")]
    report = inspect_workspace_identity(tmp_path, repos, lambda _: RemoteIdentity("R_new", "org/newer"))
    assert report["folders"][0]["status"] == "UNKNOWN"


def test_invalid_metadata_and_multiple_origins_are_unknown(tmp_path: Path) -> None:
    from github_org_sync.services.repository_identity import inspect_workspace_identity

    multiple = clone_fixture(tmp_path, "multiple", "https://github.com/org/one.git")
    run_process(["git", "config", "--add", "remote.origin.url", "https://github.com/org/two.git"], cwd=multiple)
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / ".git").mkdir()
    malformed = tmp_path / "malformed"
    malformed.mkdir()
    (malformed / ".git").write_text("not a gitdir")
    oversized = tmp_path / "oversized"
    oversized.mkdir()
    (oversized / ".git").write_text("x" * 4097)
    bad_link = tmp_path / "bad_link"
    bad_link.mkdir()
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (bad_link / ".git").write_text(f"gitdir: {metadata}\n")
    with patch("github_org_sync.services.repository_identity.shutil.which", return_value=None):
        report = inspect_workspace_identity(tmp_path, [], lambda _: None)
    assert len(report["folders"]) == 5
    assert {row["status"] for row in report["folders"]} == {"UNKNOWN"}
    report = inspect_workspace_identity(tmp_path, [], lambda _: None)
    assert next(row for row in report["folders"] if row["folder"] == "multiple")["origin"] is None


def test_cli_identity_bad_workspace_and_text(tmp_path: Path, capsys) -> None:
    from github_org_sync.cli import main
    from github_org_sync.services.github_service import GitHubService

    clone_fixture(tmp_path, "new", "https://github.com/org/new.git")
    repo = Repository("new", "https://github.com/org/new", "", github_id="R_new")
    with (
        patch.object(GitHubService, "check_cli_installed", return_value="gh"),
        patch.object(GitHubService, "check_auth_status", return_value="test"),
        patch.object(GitHubService, "list_repositories", return_value=[repo]),
    ):
        assert main(["identity", "--org", "org", "--workspace", str(tmp_path)]) == 0
        assert "new: MATCHING_ORIGIN" in capsys.readouterr().out
        assert main(["identity", "--org", "org", "--workspace", str(tmp_path / "absent"), "--json"]) == 1
        assert "Workspace identity preview failed" in capsys.readouterr().out
