import json
import subprocess
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from github_org_sync.cli import EXIT_ATTENTION, main
from github_org_sync.models.repo_state import RepoState
from github_org_sync.models.repository import Repository
from github_org_sync.services.git_service import GitService
from github_org_sync.services.sync_service import SyncService

pytestmark = [pytest.mark.integration, pytest.mark.git]


def git(path: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def local_repositories(tmp_path: Path) -> list[Repository]:
    repos = []
    for name, branch, count in (("first-repo", "first-branch", 1), ("second-repo", "second-branch", 2)):
        url = f"https://github.com/example-org/{name}.git"
        path = tmp_path / name
        path.mkdir()
        for args in (
            ["init", "--initial-branch", branch],
            [
                "-c",
                "user.name=Test User",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgSign=false",
                "commit",
                "--allow-empty",
                "-m",
                "Base",
            ],
            ["remote", "add", "origin", url],
            ["update-ref", f"refs/remotes/origin/{branch}", "HEAD"],
            ["branch", "--set-upstream-to", f"origin/{branch}"],
        ):
            git(path, *args)
        for i in range(count):
            (path / f"change-{i}.txt").write_text("Local change", encoding="utf-8")
        repos.append(Repository(name, url, f"git@github.com:example-org/{name}.git"))
    return repos


@pytest.mark.parametrize("output_format", ["json", "text"])
def test_cli_status_keeps_each_parallel_inspection_with_its_repo(
    tmp_path: Path,
    local_repositories: list[Repository],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_format: str,
) -> None:
    first_inspected = Event()
    second_inspected = Event()
    inspect = GitService.inspect_repo_state

    def ordered_inspect(
        self: GitService,
        path: Path,
        expected_org: str,
        expected_repo: str | None = None,
        expected_host: str = "github.com",
    ) -> RepoState:
        # Finish the first scan, then the second, before letting the first worker
        # consume its result. On the old code the second scan replaces _last_state.
        if path.name == "first-repo":
            state = inspect(self, path, expected_org, expected_repo, expected_host)
            first_inspected.set()
            assert second_inspected.wait(timeout=15)
            return state

        assert first_inspected.wait(timeout=15)
        state = inspect(self, path, expected_org, expected_repo, expected_host)
        second_inspected.set()
        return state

    monkeypatch.setattr(GitService, "inspect_repo_state", ordered_inspect)
    args = ["status", "--org", "example-org", "--workspace", str(tmp_path)]
    if output_format == "json":
        args.append("--json")
    with patch("github_org_sync.cli.GitHubService") as mock_github:
        github = mock_github.return_value
        github.check_cli_installed.return_value = "gh test stub"
        github.check_auth_status.return_value = "Offline test"
        github.list_repositories.return_value = local_repositories

        assert main(args) == EXIT_ATTENTION

    output = capsys.readouterr().out
    assert first_inspected.is_set() and second_inspected.is_set()
    if output_format == "json":
        payload = json.loads(output)
        assert (payload["schema_version"], payload["command"], payload["exit_code"]) == (
            "1.0",
            "status",
            EXIT_ATTENTION,
        )
        assert {
            name: (state["primary_status"], state["branch"], state["remote_url"], state["dirty_files_count"])
            for name, state in payload["data"].items()
        } == {
            "first-repo": ("DIRTY", "first-branch", local_repositories[0].url, 1),
            "second-repo": ("DIRTY", "second-branch", local_repositories[1].url, 2),
        }
    else:
        rows = [line.split() for line in output.splitlines() if line.startswith(("first-repo", "second-repo"))]
        assert rows == [
            ["first-repo", "DIRTY", "first-branch", "0", "0"],
            ["second-repo", "DIRTY", "second-branch", "0", "0"],
        ]


@pytest.mark.parametrize(
    "wrong_url",
    ["https://github.com/example-org/second-repo.git", "https://example.invalid/example-org/first-repo.git"],
)
def test_status_checks_expected_remote_identity(
    tmp_path: Path, local_repositories: list[Repository], wrong_url: str
) -> None:
    first_repo = local_repositories[0]
    git(tmp_path / first_repo.name, "remote", "set-url", "origin", wrong_url)

    SyncService().check_local_statuses(local_repositories, tmp_path, "example-org")

    assert first_repo.status == "WRONG_REMOTE"
    assert first_repo.state is not None
    assert first_repo.state.remote_url == wrong_url
    assert not first_repo.state.remote_matches
    assert first_repo.error_message == first_repo.state.error_message
    assert local_repositories[1].status == "DIRTY"
