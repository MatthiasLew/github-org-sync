"""GitHub user contribution fetching and summary report generation service."""

import json
import re
import shutil
import subprocess
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from github_org_sync.services.summary_analyzer import analyze_contributions
from github_org_sync.utils.process import run_process
from github_org_sync.utils.security import scrub_secrets

_scrub_secrets = scrub_secrets


class WorkSummaryError(Exception):
    """Base error for work summary operations."""


class GHNotInstalledError(WorkSummaryError):
    """gh CLI is missing."""


class GHNotAuthorizedError(WorkSummaryError):
    """gh CLI is not logged in."""


_PAGE_SIZE = 100
_MAX_REPOSITORIES = 100
_MAX_PR_PAGES = 100

_PR_FIELDS = """
fragment MonthlyPullRequests on CreatedPullRequestContributionConnection {
  nodes {
    occurredAt
    pullRequest { id title body url repository { nameWithOwner owner { login } } }
  }
  totalCount
  pageInfo { hasNextPage endCursor }
}
"""

GRAPHQL_QUERY = (
    """
query($login:String!,$from:DateTime!,$to:DateTime!){
  user(login:$login){
    contributionsCollection(from:$from,to:$to){
      totalCommitContributions
      totalPullRequestContributions
      totalRepositoriesWithContributedCommits
      totalRepositoriesWithContributedPullRequests
      commitContributionsByRepository(maxRepositories:REPO_LIMIT){
        repository{nameWithOwner owner{login} primaryLanguage{name}}
        contributions(first:PAGE_SIZE){
          nodes{commitCount isRestricted occurredAt}
          totalCount
          pageInfo{hasNextPage}
        }
      }
      pullRequestContributionsByRepository(maxRepositories:REPO_LIMIT){
        repository{nameWithOwner owner{login} primaryLanguage{name}}
        contributions(first:1){totalCount}
      }
      pullRequestContributions(first:PAGE_SIZE){...MonthlyPullRequests}
    }
  }
}
""".replace("REPO_LIMIT", str(_MAX_REPOSITORIES)).replace("PAGE_SIZE", str(_PAGE_SIZE))
    + _PR_FIELDS
)

_PR_PAGE_QUERY = (
    """
query($login:String!,$from:DateTime!,$to:DateTime!,$cursor:String!){
  user(login:$login){
    contributionsCollection(from:$from,to:$to){
      pullRequestContributions(first:PAGE_SIZE,after:$cursor){...MonthlyPullRequests}
    }
  }
}
""".replace("PAGE_SIZE", str(_PAGE_SIZE))
    + _PR_FIELDS
)


_SENTINEL = object()


class WorkSummaryService:
    """Service to fetch monthly contributions and build summaries."""

    def __init__(self, gh_path: str | None | object = _SENTINEL) -> None:
        if gh_path is _SENTINEL:
            self.gh_path = shutil.which("gh")
        else:
            self.gh_path = gh_path if isinstance(gh_path, str) else None

    def check_gh(self) -> bool:
        """Check if gh CLI is installed."""
        return bool(self.gh_path)

    def _run_gh(self, args: list[str]) -> str:
        """Run a gh command with run_process and return stdout."""
        if not self.gh_path:
            raise GHNotInstalledError("GitHub CLI (gh) not found. Install and run `gh auth login`.")
        try:
            cp = run_process([self.gh_path, *args], timeout=30)
            if cp.returncode != 0:
                # gh can exit 1 for GraphQL errors even when the response contains usable data.
                if args[:2] == ["api", "graphql"] and cp.stdout:
                    with suppress(json.JSONDecodeError):
                        payload = json.loads(cp.stdout)
                        if (
                            isinstance(payload, dict)
                            and payload.get("errors")
                            and isinstance(payload.get("data"), dict)
                        ):
                            return cp.stdout
                err = cp.stderr or ""
                lowered = err.lower()
                if "unauthorized" in lowered or "not logged" in lowered or "authentication" in lowered:
                    raise GHNotAuthorizedError(f"gh not authorized: {_scrub_secrets(err)}")
                raise WorkSummaryError(f"gh command failed: {_scrub_secrets(err)}")
            return cp.stdout or ""
        except (subprocess.SubprocessError, OSError) as exc:
            raise WorkSummaryError(f"Failed to execute gh CLI: {_scrub_secrets(str(exc))}") from exc

    def get_current_user(self) -> str:
        """Return the login of the currently authenticated GitHub user."""
        out = self._run_gh(["api", "user", "--jq", ".login"])
        return out.strip()

    @staticmethod
    def parse_month(month_str: str) -> tuple[int, int]:
        """Parse YYYY-MM string to (year, month)."""
        if not re.fullmatch(r"\d{4}-\d{2}", month_str):
            raise ValueError(f"Month must be YYYY-MM, got {month_str!r}")
        year, month = map(int, month_str.split("-"))
        if not 1 <= month <= 12:
            raise ValueError(f"Invalid month: {month_str!r}")
        return year, month

    @staticmethod
    def month_bounds(year: int, month: int) -> tuple[str, str]:
        """Return ISO DateTime bounds for a month in UTC."""
        start = datetime(year, month, 1, 0, 0, 0, tzinfo=UTC)
        if month == 12:
            end = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=UTC)
        else:
            end = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=UTC)
        end_inclusive = end - timedelta(seconds=1)
        return start.isoformat(), end_inclusive.isoformat()

    def _fetch_collection(
        self,
        query: str,
        variables: list[str],
        cursor: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        args = ["api", "graphql", "-f", f"query={query}", *variables]
        if cursor is not None:
            args.extend(["-f", f"cursor={cursor}"])
        try:
            payload = json.loads(self._run_gh(args))
        except json.JSONDecodeError as exc:
            raise WorkSummaryError(f"Invalid JSON from gh: {_scrub_secrets(str(exc))}") from exc
        if not isinstance(payload, dict):
            raise WorkSummaryError("Invalid GraphQL response from GitHub.")
        data = payload.get("data")
        user = data.get("user") if isinstance(data, dict) else None
        collection = user.get("contributionsCollection") if isinstance(user, dict) else None
        errors = payload.get("errors")
        if not isinstance(collection, dict):
            if errors:
                raise WorkSummaryError(f"GitHub GraphQL errors: {_scrub_secrets(str(errors))}")
            raise WorkSummaryError("No contribution data returned from GitHub.")
        return collection, bool(errors)

    def _read_pull_requests(
        self,
        collection: dict[str, Any],
        variables: list[str],
        had_errors: bool,
        issues: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        total = collection.get("totalPullRequestContributions")
        expected_count = total if isinstance(total, int) else 0
        for page_number in range(1, _MAX_PR_PAGES + 1):
            page = collection.get("pullRequestContributions")
            if not isinstance(page, dict) or not isinstance(page.get("nodes"), list):
                issues.append(("pull_requests", "invalid_page"))
                break
            count = page.get("totalCount")
            if isinstance(count, int):
                expected_count = max(expected_count, count)
            for node in page["nodes"]:
                pr = node.get("pullRequest") if isinstance(node, dict) else None
                repo = pr.get("repository") if isinstance(pr, dict) else None
                owner = repo.get("owner") if isinstance(repo, dict) else None
                if not isinstance(pr, dict) or not isinstance(repo, dict) or not isinstance(owner, dict):
                    issues.append(("pull_requests", "missing_details"))
                    continue
                url = pr.get("url")
                identity = pr.get("id") or url
                if not isinstance(identity, str) or not identity:
                    issues.append(("pull_requests", "missing_details"))
                    continue
                if identity in seen_ids:
                    continue
                seen_ids.add(identity)
                rows.append(
                    {
                        "repo_name_with_owner": repo.get("nameWithOwner", ""),
                        "owner": owner.get("login", ""),
                        "title": pr.get("title", ""),
                        "body": pr.get("body", ""),
                        "url": url or "",
                        "occurred_at": node.get("occurredAt", ""),
                    }
                )
            if had_errors:
                break
            page_info = page.get("pageInfo")
            if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
                issues.append(("pull_requests", "invalid_page"))
                break
            if not page_info["hasNextPage"]:
                if len(rows) < expected_count:
                    issues.append(("pull_requests", "count_mismatch"))
                break
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen_cursors or not page["nodes"]:
                issues.append(("pull_requests", "invalid_cursor"))
                break
            if page_number == _MAX_PR_PAGES:
                issues.append(("pull_requests", "page_limit"))
                break
            seen_cursors.add(cursor)
            try:
                collection, had_errors = self._fetch_collection(_PR_PAGE_QUERY, variables, cursor)
            except WorkSummaryError:
                issues.append(("pull_requests", "request_failed"))
                break
            if had_errors:
                issues.append(("pull_requests", "graphql_errors"))
        return rows

    def fetch_contributions(self, login: str, year: int, month: int) -> dict[str, Any]:
        """Fetch monthly contributions and record any known gaps."""
        from_dt, to_dt = self.month_bounds(year, month)
        variables = ["-f", f"login={login}", "-f", f"from={from_dt}", "-f", f"to={to_dt}"]
        collection, had_errors = self._fetch_collection(GRAPHQL_QUERY, variables)
        issues: list[tuple[str, str]] = [("collection", "graphql_errors")] if had_errors else []
        result: dict[str, Any] = {
            "user": login,
            "month": f"{year:04d}-{month:02d}",
            "from": from_dt,
            "to": to_dt,
            "commit_contributions_by_repo": [],
            "pr_contributions_by_repo": [],
            "commits": [],
            "pull_requests": self._read_pull_requests(collection, variables, had_errors, issues),
        }

        for dataset, field, total_field in (
            (
                "commit_contributions_by_repo",
                "commitContributionsByRepository",
                "totalRepositoriesWithContributedCommits",
            ),
            (
                "pr_contributions_by_repo",
                "pullRequestContributionsByRepository",
                "totalRepositoriesWithContributedPullRequests",
            ),
        ):
            groups = collection.get(field)
            if not isinstance(groups, list):
                issues.append((dataset, "missing_details"))
                continue
            total = collection.get(total_field)
            truncated = len(groups) < total if isinstance(total, int) else len(groups) >= _MAX_REPOSITORIES
            if truncated:
                issues.append((dataset, "repository_limit"))

            for group in groups:
                repo = group.get("repository") if isinstance(group, dict) else None
                contributions = group.get("contributions") if isinstance(group, dict) else None
                if not isinstance(repo, dict) or not isinstance(contributions, dict):
                    issues.append((dataset, "missing_details"))
                    continue
                owner = repo.get("owner")
                if not isinstance(owner, dict) or not repo.get("nameWithOwner"):
                    issues.append((dataset, "missing_details"))
                    continue
                language = repo.get("primaryLanguage")
                row = {
                    "name_with_owner": repo.get("nameWithOwner", ""),
                    "owner": owner.get("login", ""),
                    "primary_language": language.get("name") if isinstance(language, dict) else None,
                }
                total_count = contributions.get("totalCount")
                if dataset == "commit_contributions_by_repo":
                    nodes = contributions.get("nodes")
                    if not isinstance(nodes, list):
                        issues.append((dataset, "missing_details"))
                        continue
                    commit_sum = sum(
                        node["commitCount"]
                        for node in nodes
                        if isinstance(node, dict) and isinstance(node.get("commitCount"), int)
                    )
                    if any(
                        not isinstance(node, dict) or not isinstance(node.get("commitCount"), int) for node in nodes
                    ):
                        issues.append((dataset, "missing_details"))
                    page_info = contributions.get("pageInfo") or {}
                    if (isinstance(page_info, dict) and page_info.get("hasNextPage")) or (
                        isinstance(total_count, int) and total_count > commit_sum
                    ):
                        issues.append((dataset, "contribution_limit"))
                    row["commit_count"] = commit_sum
                else:
                    if not isinstance(total_count, int):
                        issues.append((dataset, "missing_details"))
                        nodes = contributions.get("nodes")
                        total_count = len(nodes) if isinstance(nodes, list) else 0
                    row["pr_count"] = total_count
                result[dataset].append(row)

        commit_total = collection.get("totalCommitContributions")
        if isinstance(commit_total, int) and commit_total > sum(
            row["commit_count"] for row in result["commit_contributions_by_repo"]
        ):
            issues.append(("commit_contributions_by_repo", "count_mismatch"))

        result["completeness"] = {
            "status": "partial" if issues else "complete",
            "issues": [{"dataset": dataset, "reason": reason} for dataset, reason in dict.fromkeys(issues)],
        }
        return result

    def generate_summary(
        self,
        login: str,
        year: int,
        month: int,
        excluded_owner: str | None = None,
        target_org: str | None = None,
    ) -> dict[str, Any]:
        """Fetch and analyze contributions in one go."""
        raw_data = self.fetch_contributions(login, year, month)
        completeness = raw_data.pop("completeness")
        report = analyze_contributions(
            raw_data,
            excluded_owner=excluded_owner,
            target_org=target_org,
        )
        report["completeness"] = completeness
        return report

    @staticmethod
    def generate_markdown(report: dict[str, Any]) -> str:
        """Return a formatted Markdown report."""
        month = report.get("month", "")
        user = report.get("user", "")
        projects = report.get("projects", [])
        main = report.get("main_areas", [])
        work = report.get("top_work", [])
        learned = report.get("what_learned", [])

        lines = [
            f"# Miesięczne podsumowanie pracy — {month}",
            "",
            f"**Konto GitHub:** {user}",
            f"**Okres:** {month}",
            "",
        ]

        completeness = report.get("completeness", {})
        if completeness.get("status") == "partial":
            dataset_labels = {
                "collection": "odpowiedź GitHub",
                "pull_requests": "szczegóły PR-ów",
                "commit_contributions_by_repo": "commity według repozytorium",
                "pr_contributions_by_repo": "PR-y według repozytorium",
            }
            affected = ", ".join(dict.fromkeys(dataset_labels[issue["dataset"]] for issue in completeness["issues"]))
            lines.extend(
                [
                    "> **Raport częściowy.** Liczby i listy mogą pomijać dane, także gdy widoczna liczba wynosi zero.",
                    f"> Dane mogą być niepełne w następujących zbiorach: {affected}.",
                    "",
                ]
            )

        lines.extend(
            [
                "## Krótkie statystyki",
                "",
                f"- **Repozytoria:** {len(report.get('repositories', []))}",
                f"- **Commity:** {report.get('total_commits', 0)}",
                f"- **PR-y:** {report.get('total_prs', 0)}",
                "",
                "## Projekty",
                "",
            ]
        )

        for p in projects:
            lang = f" ({p['language']})" if p.get("language") else ""
            lines.append(f"- **{p['name']}**{lang} — commity: {p['commits']}, PR-y: {p['prs']}")

        lines.extend(["", "## Główne obszary zmian", ""])
        for item in main:
            lines.append(f"- {item}")

        lines.extend(["", "## Najważniejsze wykonane prace", ""])
        for item in work:
            lines.append(item)

        lines.extend(["", "## Czego się nauczyłem / Kluczowe technologie", ""])
        for item in learned:
            lines.append(item)

        return "\n".join(lines)

    @staticmethod
    def generate_json(report: dict[str, Any]) -> str:
        """Return raw data used by the report as formatted JSON."""
        return json.dumps(report, indent=2, ensure_ascii=False)

    def save_reports(
        self,
        report: dict[str, Any],
        md_path: Path | str | None = None,
        json_path: Path | str | None = None,
    ) -> tuple[Path | None, Path | None]:
        """Save Markdown and/or JSON reports to disk."""
        saved_md: Path | None = None
        saved_json: Path | None = None

        if md_path:
            p_md = Path(md_path)
            p_md.parent.mkdir(parents=True, exist_ok=True)
            p_md.write_text(self.generate_markdown(report), encoding="utf-8")
            saved_md = p_md

        if json_path:
            p_json = Path(json_path)
            p_json.parent.mkdir(parents=True, exist_ok=True)
            p_json.write_text(self.generate_json(report), encoding="utf-8")
            saved_json = p_json

        return saved_md, saved_json
