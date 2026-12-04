import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict

DOC = Path(__file__).resolve().parents[2] / "docs" / "WORKTREE_HANDOFF.md"
REMOTE = "https://fixture-user:synthetic-secret@github.com/example-org/worktree-fixture.git"
BRANCH = "refs/heads/main"
UPSTREAM = "refs/remotes/origin/main"


class Reading(TypedDict):
    head: str
    dirty: bool
    upstream_tip: str | None
    ahead: int | None
    behind: int | None


def verdict(source: Reading, target: Reading, expected: str, observed: str | None) -> str:
    """Apply the documented decision table to the two sanitized records."""
    source_current = observed is not None and source["upstream_tip"] == observed
    ahead = source["ahead"]
    if source["dirty"] or (source_current and ahead is not None and ahead > 0):
        return "work only here"
    if observed is not None and all(
        not row["dirty"]
        and row["head"] == expected
        and row["upstream_tip"] == observed
        and row["ahead"] == row["behind"] == 0
        for row in (source, target)
    ):
        return "same state"
    return "cannot confirm"


@unittest.skipUnless(shutil.which("git"), "Git is required")
class TestWorktreeHandoff(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="worktree-handoff-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source"
        self.target = self.root / "destination"
        self.origin = self.root / "upstream-fixture"
        self.trace = self.root / "git-check.trace"
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.git(self.root, "init", "-b", "main", str(self.origin))
        (self.origin / "tracked.txt").write_text("synthetic-file-body", encoding="utf-8")
        self.git(self.origin, "add", "tracked.txt")
        self.git(self.origin, "commit", "-m", "Initial snapshot")
        for checkout in (self.source, self.target):
            self.git(self.root, "clone", "--no-local", str(self.origin), str(checkout))
            self.git(checkout, "remote", "set-url", "origin", REMOTE)
        self.expected = self.git(self.origin, "rev-parse", "HEAD").strip()

    def run_git(self, cwd: Path, args: list[str], *, inspecting: bool = False) -> subprocess.CompletedProcess[str]:
        env = (
            {**self.env, "GIT_ALLOW_PROTOCOL": "none", "GIT_TRACE2_EVENT": str(self.trace)} if inspecting else self.env
        )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            creationflags=flags,
            check=False,
        )

    def git(self, cwd: Path, *args: str) -> str:
        result = self.run_git(cwd, list(args))
        result.check_returncode()
        return result.stdout

    def inspect(self, checkout: Path, branch: str = BRANCH) -> Reading:
        # Run the exact public Git commands shown in the guide against real repositories.
        commands = [
            shlex.split(line)[1:]
            for block in DOC.read_text(encoding="utf-8").split("```sh\n")[1:]
            for line in block.split("```", 1)[0].splitlines()
        ]
        results = [self.run_git(checkout, command, inspecting=True) for command in commands]
        for i, result in enumerate(results):
            allowed = (0, 1) if i == 3 else ((0, 128) if i > 6 else (0,))
            self.assertIn(result.returncode, allowed, result.stderr)
        listing, prefix, shallow, config, index, remote, status, upstream, tip = [result.stdout for result in results]
        checkout_path = checkout.resolve().as_posix()
        record = next(
            block.splitlines()
            for block in listing.strip().split("\n\n")
            if block.splitlines()[0] == f"worktree {checkout_path}"
        )
        self.assertIn(f"branch {branch}", record)
        self.assertFalse(any(line.split()[0] in {"bare", "detached", "prunable"} for line in record))
        self.assertEqual(prefix.strip(), "")
        self.assertEqual(shallow.strip(), "false")
        self.assertTrue(set(config.splitlines()) <= {"filter.lfs.clean", "filter.lfs.process"})
        self.assertTrue(all(line[0] != "S" and not line[0].islower() for line in index.splitlines()))
        self.assertTrue(all(line.split()[1] != "160000" for line in index.splitlines()))
        self.assertEqual(remote.strip(), REMOTE)

        headers = dict(line[2:].split(" ", 1) for line in status.splitlines() if line.startswith("# "))
        head = headers["branch.oid"]
        self.assertIn(f"HEAD {head}", record)
        self.assertEqual(headers["branch.head"], branch.removeprefix("refs/heads/"))
        dirty = any(line.startswith(("1 ", "2 ", "u ", "? ")) for line in status.splitlines())
        ahead = behind = upstream_tip = None
        if upstream.strip() == UPSTREAM and tip.strip() and "branch.ab" in headers:
            upstream_tip = tip.strip()
            ahead, behind = map(abs, map(int, headers["branch.ab"].split()))
        report: Reading = {"head": head, "dirty": dirty, "upstream_tip": upstream_tip, "ahead": ahead, "behind": behind}
        serialized = json.dumps(report)
        for private in (
            str(self.root),
            self.root.as_posix(),
            "synthetic-secret",
            "synthetic-file-body",
            "tracked.txt",
            "synthetic-untracked.txt",
        ):
            self.assertNotIn(private, serialized)
        return report

    def snapshot(self) -> dict[Path, tuple[int, bytes]]:
        return {
            path.relative_to(self.root): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
            for path in self.root.rglob("*")
            if path.is_file() and path != self.trace
        }

    def assert_no_git_children(self) -> None:
        events = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(event["event"] == "child_start" for event in events))

    def assert_verdict(self, expected_verdict: str, observed: str | None) -> tuple[Reading, Reading]:
        before = self.snapshot()
        left, right = self.inspect(self.source), self.inspect(self.target)
        self.assertEqual(verdict(left, right, self.expected, observed), expected_verdict)
        self.assertEqual(before, self.snapshot())
        self.assert_no_git_children()
        return left, right

    def test_same_sha_with_current_upstream(self) -> None:
        self.assert_verdict("same state", self.expected)

    def test_different_destination_sha(self) -> None:
        self.git(self.target, "commit", "--allow-empty", "-m", "Different destination")
        left, right = self.assert_verdict("cannot confirm", self.expected)
        self.assertNotEqual(left["head"], right["head"])

    def test_uncommitted_source_without_upstream_observation(self) -> None:
        (self.source / "synthetic-untracked.txt").write_text("synthetic-file-body", encoding="utf-8")
        self.assert_verdict("work only here", None)

    def test_commit_absent_from_observed_upstream(self) -> None:
        self.git(self.source, "commit", "--allow-empty", "-m", "Source-only commit")
        self.assert_verdict("work only here", self.expected)
        self.assert_verdict("cannot confirm", None)

    def test_no_upstream(self) -> None:
        self.git(self.source, "branch", "--unset-upstream")
        left, _ = self.assert_verdict("cannot confirm", self.expected)
        self.assertEqual((left["upstream_tip"], left["ahead"], left["behind"]), (None, None, None))

    def test_stale_cached_refs(self) -> None:
        self.git(self.origin, "commit", "--allow-empty", "-m", "Advance upstream")
        observed = self.git(self.origin, "rev-parse", "HEAD").strip()
        left, right = self.assert_verdict("cannot confirm", observed)
        self.assertEqual(left, right)
        self.assertEqual(left["ahead"], 0)
        self.assertNotEqual(left["upstream_tip"], observed)

    def test_no_fresh_observation(self) -> None:
        self.assert_verdict("cannot confirm", None)

    def test_linked_worktrees_keep_their_own_status(self) -> None:
        linked = self.root / "linked task"
        self.git(self.source, "worktree", "add", "-b", "linked-task", str(linked))
        self.git(linked, "branch", "--set-upstream-to", "origin/main")
        self.git(linked, "commit", "--allow-empty", "-m", "Linked-only commit")
        (linked / "tracked.txt").write_text("synthetic-file-body changed", encoding="utf-8")
        (linked / "synthetic-untracked.txt").write_text("synthetic-file-body", encoding="utf-8")
        self.git(self.source, "config", "filter.lfs.clean", "unexpected-filter-program")
        self.git(self.source, "config", "filter.lfs.process", "unexpected-filter-program")
        before = self.snapshot()
        main = self.inspect(self.source)
        task = self.inspect(linked, "refs/heads/linked-task")
        self.assertEqual((main["head"], main["dirty"], main["ahead"]), (self.expected, False, 0))
        self.assertNotEqual(task["head"], main["head"])
        self.assertEqual((task["dirty"], task["ahead"]), (True, 1))
        self.assertEqual(before, self.snapshot())
        self.assert_no_git_children()
