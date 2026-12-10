import json
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from github_org_sync.models.repo_state import RepoState
from github_org_sync.models.repository import Repository
from github_org_sync.models.sync_result import SyncResult
from github_org_sync.services.git_service import GitService
from github_org_sync.services.report_service import ReportService
from github_org_sync.services.sync_service import SyncService


@pytest.fixture
def mock_git_service() -> MagicMock:
    return MagicMock(spec=GitService)


@pytest.fixture
def sync_service(mock_git_service: MagicMock) -> SyncService:
    return SyncService(git_service=mock_git_service)


@pytest.mark.unit
def test_filter_repositories(sync_service: SyncService) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1", is_archived=False, is_fork=False),
        Repository("repo2", "url2", "ssh2", is_archived=True, is_fork=False),
        Repository("repo3", "url3", "ssh3", is_archived=False, is_fork=True),
        Repository("repo4", "url4", "ssh4", is_archived=True, is_fork=True),
    ]

    # 1. No archived, with forks
    f1 = sync_service.filter_repositories(repos, include_archived=False, include_forks=True)
    assert len(f1) == 2
    assert [r.name for r in f1] == ["repo1", "repo3"]

    # 2. With archived, no forks
    f2 = sync_service.filter_repositories(repos, include_archived=True, include_forks=False)
    assert len(f2) == 2
    assert [r.name for r in f2] == ["repo1", "repo2"]

    # 3. With both
    f3 = sync_service.filter_repositories(repos, include_archived=True, include_forks=True)
    assert len(f3) == 4


@pytest.mark.unit
def test_check_local_statuses(sync_service: SyncService, mock_git_service: MagicMock) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1"),
        Repository("repo2", "url2", "ssh2"),
    ]

    states = {
        "repo1": RepoState(
            exists=True,
            is_git_repo=True,
            branch="main",
            upstream="origin/main",
            remote_url="https://github.com/org/repo1",
            remote_matches=True,
        ),
        "repo2": RepoState(exists=False, is_git_repo=False),
    }
    mock_git_service.inspect_repo_state.side_effect = lambda path, expected_org, expected_repo: states[expected_repo]

    workspace = Path("/dummy/workspace")
    checked = sync_service.check_local_statuses(repos, workspace, "org")

    assert checked[0].status == "UP_TO_DATE"
    assert checked[0].branch == "main"
    assert checked[0].local_path == workspace / "repo1"

    assert checked[1].status == "MISSING"
    assert [repo.state for repo in checked] == [states["repo1"], states["repo2"]]
    assert checked[1].local_path == workspace / "repo2"


@pytest.mark.unit
def test_sync_repositories_clone_and_skip(
    sync_service: SyncService, mock_git_service: MagicMock, tmp_path: Path
) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1", status="MISSING"),
        Repository("repo2", "url2", "ssh2", status="WRONG_REMOTE"),
        Repository("repo3", "url3", "ssh3", status="UP_TO_DATE"),
    ]

    mock_git_service.clone.return_value = SyncResult(
        repo_name="repo1",
        requested_action="CLONE",
        performed_action="CLONED",
        before_status="MISSING",
        after_status="UP_TO_DATE",
        duration=1.0,
        result="Cloned",
    )
    mock_git_service.sync.return_value = SyncResult(
        repo_name="repo3",
        requested_action="SYNC",
        performed_action="UPDATED",
        before_status="UP_TO_DATE",
        after_status="UP_TO_DATE",
        duration=0.5,
        result="Sync",
    )

    workspace = tmp_path / "workspace"
    results = sync_service.sync_repositories(repos, workspace, "org", {"use_ssh": False})

    assert len(results) == 3

    # repo1
    assert results[0].repo_name == "repo1"
    assert results[0].performed_action == "CLONED"

    # repo2 skipped
    assert results[1].repo_name == "repo2"
    assert results[1].performed_action == "SKIPPED"
    assert results[1].requested_action == "SYNC"

    # repo3 sync
    assert results[2].repo_name == "repo3"
    assert results[2].performed_action == "UPDATED"


@pytest.mark.unit
def test_sync_repositories_empty_queue(sync_service: SyncService, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    results = sync_service.sync_repositories([], workspace, "org", {})
    assert results == []


@pytest.mark.unit
def test_sync_repositories_cancellation(sync_service: SyncService, mock_git_service: MagicMock, tmp_path: Path) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1", status="MISSING"),
        Repository("repo2", "url2", "ssh2", status="MISSING"),
    ]

    mock_git_service.clone.return_value = SyncResult(
        repo_name="repo1",
        requested_action="CLONE",
        performed_action="CLONED",
        before_status="MISSING",
        after_status="UP_TO_DATE",
        duration=1.0,
        result="Cloned",
    )

    cancelled = Event()

    def cancel_after_clone(_current: int, _total: int, repo: Repository, result: SyncResult) -> None:
        if repo.name == "repo1" and result.performed_action == "CLONED":
            cancelled.set()

    workspace = tmp_path / "workspace"
    results = sync_service.sync_repositories(
        repos,
        workspace,
        "org",
        {"use_ssh": False},
        progress_callback=cancel_after_clone,
        is_cancelled_callback=cancelled.is_set,
        max_workers=1,
    )

    assert len(results) == 2
    assert {result.repo_name: result.performed_action for result in results} == {
        "repo1": "CLONED",
        "repo2": "CANCELLED",
    }
    mock_git_service.clone.assert_called_once_with(repos[0], workspace / "repo1", use_ssh=False, dry_run=False)


@pytest.mark.unit
def test_sync_repositories_cancel_before_sync(sync_service: SyncService, tmp_path: Path) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1", status="MISSING"),
        Repository("repo2", "url2", "ssh2", status="MISSING"),
    ]
    # Cancel immediately
    workspace = tmp_path / "workspace"
    results = sync_service.sync_repositories(
        repos, workspace, "org", {"use_ssh": False}, is_cancelled_callback=lambda: True
    )

    assert len(results) == 2
    assert results[0].performed_action == "CANCELLED"
    assert results[1].performed_action == "CANCELLED"


@pytest.mark.unit
def test_sync_repositories_dry_run(sync_service: SyncService, mock_git_service: MagicMock, tmp_path: Path) -> None:
    repos = [
        Repository("repo1", "url1", "ssh1", status="MISSING"),
    ]

    mock_git_service.clone.return_value = SyncResult(
        repo_name="repo1",
        requested_action="CLONE",
        performed_action="NO_CHANGE",
        before_status="MISSING",
        after_status="MISSING",
        duration=0.1,
        result="[DRY-RUN]",
    )

    workspace = tmp_path / "workspace"
    results = sync_service.sync_repositories(repos, workspace, "org", {"dry_run": True})
    assert len(results) == 1
    assert results[0].performed_action == "NO_CHANGE"


@pytest.mark.unit
def test_report_service_generation(tmp_path: Path) -> None:
    results = [
        SyncResult(
            repo_name="repo1",
            requested_action="CLONE",
            performed_action="CLONED",
            before_status="MISSING",
            after_status="UP_TO_DATE",
            duration=1.2,
            result="Cloned",
        ),
        SyncResult(
            repo_name="repo2",
            requested_action="SYNC",
            performed_action="FAILED",
            before_status="UP_TO_DATE",
            after_status="UP_TO_DATE",
            duration=0.5,
            error="Error message with gho_abcdef1234567890 token",  # Test secret redact in report
        ),
    ]

    with patch.object(ReportService, "get_reports_dir") as mock_reports_dir:
        mock_reports_dir.return_value = tmp_path

        json_path, md_path = ReportService.generate_reports(
            organization="myorg",
            workspace=Path("/dummy/workspace"),
            auth_user="MatthiasLew",
            protocol="https",
            options={"dry_run": False},
            results=results,
        )

        assert json_path.exists()
        assert md_path.exists()

        # Verify JSON content
        with json_path.open(encoding="utf-8") as fh:
            data = json.load(fh)
            assert data["organization"] == "myorg"
            assert data["authenticated_user"] == "MatthiasLew"
            assert len(data["results"]) == 2
            assert data["results"][0]["repository"] == "repo1"
            # The token in error should be scrubbed in reports as well
            assert "gho_" not in data["results"][1]["error"]

        # Verify MD content and Unicode support
        md_text = md_path.read_text(encoding="utf-8")
        assert "# Sync Report - myorg" in md_text
        assert "repo1" in md_text
        assert "repo2" in md_text
        assert "gho_" not in md_text


@pytest.mark.unit
def test_sync_service_check_local_statuses_cancelled(sync_service: SyncService) -> None:
    repos = [Repository("repo1", "url1", "ssh1")]
    # Cancelled immediately
    res = sync_service.check_local_statuses(repos, Path("/dummy"), "myorg", is_cancelled_callback=lambda: True)
    assert len(res) == 1
    # Status was not inspected
    assert res[0].status == "MISSING"


@pytest.mark.unit
def test_sync_service_sync_repositories_cancelled_and_metadata(
    sync_service: SyncService, mock_git_service: MagicMock, tmp_path: Path
) -> None:
    repos = [Repository("repo1", "url1", "ssh1", status="MISSING")]
    progress_called = []

    # Cancelled callback returns True during sync
    res = sync_service.sync_repositories(
        repos,
        tmp_path,
        "myorg",
        options={},
        progress_callback=lambda c, t, r, s: progress_called.append((c, t)),
        is_cancelled_callback=lambda: True,
    )
    assert len(res) == 1
    assert res[0].performed_action == "CANCELLED"
    assert len(progress_called) == 1

    # Metadata branch, ahead, behind populated
    mock_git_service.sync.return_value = SyncResult(
        repo_name="repo1",
        requested_action="SYNC",
        performed_action="UPDATED",
        before_status="BEHIND",
        after_status="UP_TO_DATE",
        duration=0.5,
        local_branch="feature-1",
        ahead=1,
        behind=0,
    )
    repos2 = [Repository("repo1", "url1", "ssh1", status="BEHIND")]
    res2 = sync_service.sync_repositories(repos2, tmp_path, "myorg", options={})
    assert res2[0].performed_action == "UPDATED"
    assert repos2[0].branch == "feature-1"
    assert repos2[0].ahead == 1
    assert repos2[0].behind == 0
