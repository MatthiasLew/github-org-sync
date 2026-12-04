import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from github_org_sync.cli import EXIT_ATTENTION, EXIT_SUCCESS, main


def pr(number: int, owner: str = "fixture-org") -> dict[str, Any]:
    return {
        "occurredAt": "2026-08-10T10:00:00Z",
        "pullRequest": {
            "id": f"{owner}-{number}",
            "title": f"Synthetic work {number}",
            "body": "",
            "url": f"https://github.com/{owner}/project/pull/{number}",
            "repository": {"nameWithOwner": f"{owner}/project", "owner": {"login": owner}},
        },
    }


def page(
    nodes: list[dict[str, Any]],
    *,
    cursor: str | None = None,
    has_next: bool = False,
    total: int | None = None,
    **other: Any,
) -> dict[str, Any]:
    collection = {
        "commitContributionsByRepository": [],
        "pullRequestContributionsByRepository": [],
        "pullRequestContributions": {
            "nodes": nodes,
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
            **({"totalCount": total} if total is not None else {}),
        },
        **other,
    }
    return {"data": {"user": {"contributionsCollection": collection}}}


class TestMonthlyReport(unittest.TestCase):
    def run_report(
        self,
        responses: list[dict[str, Any] | str | subprocess.CompletedProcess[str]],
        *,
        org: str | None = None,
    ) -> tuple[int, dict[str, Any], str, list[list[str]], str]:
        calls = []
        pending = iter(responses)

        def fake_gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(args[:3], ["gh-fixture", "api", "graphql"])
            calls.append(args)
            payload = next(pending)
            if isinstance(payload, subprocess.CompletedProcess):
                return payload
            if isinstance(payload, str):
                return subprocess.CompletedProcess(args, 1, "", payload)
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        with tempfile.TemporaryDirectory(prefix="monthly-report-") as temp:
            md, js = Path(temp) / "report.md", Path(temp) / "report.json"
            args = ["summary", "--month", "2026-08", "--user", "fixture", "--md", str(md), "--json", str(js)]
            if org is not None:
                args.extend(["--org", org])
            with (
                patch("github_org_sync.services.work_summary_service.shutil.which", return_value="gh-fixture"),
                patch("github_org_sync.services.work_summary_service.run_process", side_effect=fake_gh),
                patch("sys.stderr", new_callable=io.StringIO) as stderr,
                patch("sys.stdout", new_callable=io.StringIO),
            ):
                rc = main(args)
            return (
                rc,
                json.loads(js.read_text(encoding="utf-8")),
                md.read_text(encoding="utf-8"),
                calls,
                stderr.getvalue(),
            )

    def test_cli_exports_all_pages_without_duplicates(self) -> None:
        first = page([pr(1), pr(2)], has_next=True, cursor="page-A", total=4)
        second = page([pr(2), pr(3)], has_next=True, cursor="page-B", total=4)
        last = page([pr(4, "other-org")], total=4)
        rc, report, markdown, calls, _ = self.run_report([first, second, last], org="fixture-org")

        self.assertEqual(rc, EXIT_SUCCESS)
        self.assertEqual(len(report["raw_data"]["pull_requests"]), 4)
        self.assertEqual(report["total_prs"], 3)
        self.assertIn("Synthetic work 3", markdown)
        self.assertNotIn("Synthetic work 4", markdown)
        self.assertEqual(len(calls), 3)
        self.assertIn("cursor=page-A", calls[1])
        self.assertIn("cursor=page-B", calls[2])

        self.assertEqual(report["completeness"], {"status": "complete", "issues": []})
        self.assertNotIn("Raport częściowy", markdown)
        self.assertIn("after:$cursor", calls[1][4])
        self.assertNotIn("commitContributionsByRepository", calls[1][4])
        for args in calls:
            self.assertIn("login=fixture", args)
            self.assertIn("from=2026-08-01T00:00:00+00:00", args)
            self.assertIn("to=2026-08-31T23:59:59+00:00", args)

    def test_cli_preserves_fetched_rows_after_rate_limit(self) -> None:
        first = page([pr(1)], has_next=True, cursor="next", total=3)
        rc, report, markdown, calls, warning = self.run_report([first, "API rate limit exceeded"])
        self.assertEqual(rc, EXIT_ATTENTION)
        self.assertEqual(report["total_prs"], 1)
        self.assertEqual(len(report["raw_data"]["pull_requests"]), 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            report["completeness"],
            {"status": "partial", "issues": [{"dataset": "pull_requests", "reason": "request_failed"}]},
        )
        self.assertIn("Raport częściowy", markdown)
        self.assertIn("Synthetic work 1", markdown)
        self.assertIn("partial", warning)

    def test_cli_keeps_valid_nodes_from_partial_graphql_response(self) -> None:
        response = page([pr(2)], has_next=True, cursor="should-not-run", total=3)
        response["errors"] = [{"message": "fixture server error"}]
        failed_page = subprocess.CompletedProcess([], 1, json.dumps(response), "gh: fixture server error")
        rc, report, markdown, calls, _ = self.run_report(
            [page([pr(1)], has_next=True, cursor="next", total=3), failed_page]
        )
        self.assertEqual(rc, EXIT_ATTENTION)
        self.assertEqual(report["total_prs"], 2)
        self.assertEqual(len(calls), 2)
        self.assertIn("Synthetic work 2", markdown)
        self.assertIn({"dataset": "pull_requests", "reason": "graphql_errors"}, report["completeness"]["issues"])

    def test_cli_stops_on_missing_or_repeated_cursor(self) -> None:
        for cursor in (None, "", "same"):
            with self.subTest(cursor=cursor):
                first = page([pr(1)], has_next=True, cursor="same")
                second = page([pr(1), pr(2)], has_next=True, cursor=cursor)
                rc, report, _, calls, _ = self.run_report([first, second])
                self.assertEqual(rc, EXIT_ATTENTION)
                self.assertEqual(report["total_prs"], 2)
                self.assertEqual(len(calls), 2)
                self.assertIn(
                    {"dataset": "pull_requests", "reason": "invalid_cursor"}, report["completeness"]["issues"]
                )

    def test_cli_stops_at_page_limit(self) -> None:
        first = page([pr(1)], has_next=True, cursor="page-A")
        second = page([pr(2)], has_next=True, cursor="page-B")
        with patch("github_org_sync.services.work_summary_service._MAX_PR_PAGES", 2):
            rc, report, _, calls, _ = self.run_report([first, second])
        self.assertEqual(rc, EXIT_ATTENTION)
        self.assertEqual(report["total_prs"], 2)
        self.assertEqual(len(calls), 2)
        self.assertIn({"dataset": "pull_requests", "reason": "page_limit"}, report["completeness"]["issues"])

    def test_cli_distinguishes_partial_zero_from_complete_zero(self) -> None:
        for total in (0, 1):
            with self.subTest(total=total):
                rc, report, markdown, calls, _ = self.run_report([page([], total=total)])
                self.assertEqual(rc, EXIT_ATTENTION if total else EXIT_SUCCESS)
                self.assertEqual(report["total_prs"], 0)
                self.assertEqual(report["completeness"]["status"], "partial" if total else "complete")
                self.assertEqual("Raport częściowy" in markdown, bool(total))
                self.assertEqual(len(calls), 1)

    def test_cli_marks_capped_groups_and_preserves_group_counts(self) -> None:
        repo = {"nameWithOwner": "fixture-org/project", "owner": {"login": "fixture-org"}}
        first = page(
            [pr(1)],
            total=1,
            totalRepositoriesWithContributedCommits=2,
            totalRepositoriesWithContributedPullRequests=2,
            totalCommitContributions=50,
            commitContributionsByRepository=[
                {
                    "repository": repo,
                    "contributions": {
                        "nodes": [{"commitCount": 3}],
                        "pageInfo": {"hasNextPage": True},
                        "totalCount": 15,
                    },
                }
            ],
            pullRequestContributionsByRepository=[{"repository": repo, "contributions": {"totalCount": 4}}],
        )
        rc, report, markdown, _, _ = self.run_report([first])
        self.assertEqual(rc, EXIT_ATTENTION)
        self.assertEqual(report["total_commits"], 3)
        self.assertEqual(report["total_prs"], 4)
        self.assertEqual(report["projects"][0]["prs"], 4)
        self.assertEqual(
            {(issue["dataset"], issue["reason"]) for issue in report["completeness"]["issues"]},
            {
                ("commit_contributions_by_repo", "repository_limit"),
                ("commit_contributions_by_repo", "contribution_limit"),
                ("commit_contributions_by_repo", "count_mismatch"),
                ("pr_contributions_by_repo", "repository_limit"),
            },
        )
        self.assertIn("commity według repozytorium", markdown)
        self.assertIn("PR-y według repozytorium", markdown)
