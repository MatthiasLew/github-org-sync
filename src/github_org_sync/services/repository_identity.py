"""Read-only workspace identity preview; remote IDs describe current origins, not clone history."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_org_sync.models.repository import Repository
from github_org_sync.utils.git_url_parser import parse_git_url
from github_org_sync.utils.process import run_process

_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_OWNER = re.compile(r"[A-Za-z0-9-]+")


@dataclass(frozen=True)
class RemoteIdentity:
    github_id: str
    full_name: str


def valid_full_name(name: str) -> bool:
    parts = name.split("/")
    return (
        len(parts) == 2
        and bool(_OWNER.fullmatch(parts[0]))
        and bool(_NAME.fullmatch(parts[1]))
        and parts[1] not in (".", "..")
    )


def origin_name(url: str) -> str | None:
    # Accept only standard GitHub endpoints; do not infer identity for custom ports or credentials.
    if not re.fullmatch(
        r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/?",
        url,
        re.IGNORECASE,
    ):
        return None
    parsed = parse_git_url(url)
    if not parsed or parsed.host != "github.com":
        return None
    name = f"{parsed.owner}/{parsed.repo}"
    return name if valid_full_name(name) else None


def _safe_path(root: Path, path: Path) -> Path:
    """Check all lexical components before opening; reject symlinks/reparse points."""
    path = Path(os.path.abspath(path))  # noqa: PTH100 - resolve would follow links before checking them
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise ValueError("Linked path or reparse point")
    return path


def _read_pointer(path: Path) -> str:
    with path.open(encoding="utf-8") as file:
        value = file.read(4097)
    if len(value) > 4096 or not value.strip() or "\n" in value.strip():
        raise ValueError("Invalid Git pointer")
    return value.strip()


def _git_common_dir(root: Path, folder: Path) -> tuple[Path, bool]:
    marker = _safe_path(root, folder / ".git")
    if marker.is_dir():
        if not _safe_path(root, marker / "HEAD").is_file():
            raise ValueError("Invalid Git HEAD")
        return marker, False
    if not marker.is_file():
        raise ValueError("Invalid Git metadata")
    pointer = _read_pointer(marker)
    if not pointer.startswith("gitdir: "):
        raise ValueError("Invalid gitdir pointer")
    gitdir = _safe_path(root, folder / pointer.removeprefix("gitdir: "))
    common_pointer = gitdir / "commondir"
    if not common_pointer.exists() and not common_pointer.is_symlink():
        raise ValueError("Cannot establish common directory")
    common = _safe_path(root, gitdir / _read_pointer(_safe_path(root, common_pointer)))
    if not _safe_path(root, gitdir / "HEAD").is_file() or not common.is_dir():
        raise ValueError("Invalid common directory")
    return common, True


def _origin(root: Path, common: Path) -> str | None:
    config = _safe_path(root, common / "config")
    git = shutil.which("git")
    if not git or not config.is_file():
        return None
    # Explicit file and no includes: do not expand config outside the workspace.
    cp = run_process([git, "config", "--file", str(config), "--no-includes", "--get-all", "remote.origin.url"])
    values = cp.stdout.splitlines()
    return origin_name(values[0]) if cp.returncode == 0 and len(values) == 1 else None


def inspect_workspace_identity(
    workspace: Path,
    repositories: list[Repository],
    resolve_origin: Callable[[str], RemoteIdentity | None],
) -> dict[str, Any]:
    """Inventory direct children, never clone, fetch, move, remove or change origin."""
    root = workspace.resolve()
    catalog: dict[str, RemoteIdentity] = {}
    expected: dict[str, RemoteIdentity | None] = {}
    for repo in repositories:
        name = origin_name(repo.url)
        identity = RemoteIdentity(repo.github_id, name) if name and repo.github_id else None
        expected[repo.name.casefold()] = identity
        if identity:
            catalog[identity.full_name.casefold()] = identity

    by_id = {i.github_id: i for i in catalog.values()}
    resolved: dict[str, RemoteIdentity | None] = {}
    groups: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
    rows: list[dict[str, Any]] = []
    for folder in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
        row: dict[str, Any] = {
            "folder": folder.name,
            "status": "UNKNOWN",
            "origin": None,
            "current_repository": None,
            "github_id": None,
            "linked_worktree": False,
            "possible_duplicate": False,
        }
        try:
            _safe_path(root, folder)
            if not folder.is_dir():
                if folder.name.casefold() in expected:
                    row["status"] = "IDENTITY_CONFLICT"
                    rows.append(row)
                continue
            if not (folder / ".git").exists() and not (folder / ".git").is_symlink():
                if folder.name.casefold() in expected:
                    row["status"] = "IDENTITY_CONFLICT"
                    rows.append(row)
                continue
            common, linked = _git_common_dir(root, folder)
            row["linked_worktree"] = linked
            name = _origin(root, common)
            row["origin"] = name
            if name:
                key = name.casefold()
                if key not in resolved:
                    resolved[key] = catalog.get(key) or resolve_origin(name)
                identity = resolved[key]
                if identity and identity.github_id and valid_full_name(identity.full_name):
                    row["current_repository"] = identity.full_name
                    row["github_id"] = identity.github_id
                    intended = expected.get(folder.name.casefold())
                    listed = by_id.get(identity.github_id)
                    if intended and intended.github_id != identity.github_id:
                        row["status"] = (
                            "UNKNOWN"
                            if intended.full_name.casefold() == identity.full_name.casefold()
                            else "IDENTITY_CONFLICT"
                        )
                    elif listed and listed.full_name.casefold() != identity.full_name.casefold():
                        row["status"] = "UNKNOWN"
                    elif listed and linked:
                        row["status"] = "LINKED_WORKTREE"
                    elif listed:
                        row["status"] = (
                            "MATCHING_ORIGIN"
                            if folder.name.casefold() == listed.full_name.split("/")[1].casefold()
                            else "POSSIBLE_RENAMED"
                        )
                    elif identity.full_name.casefold() in catalog or folder.name.casefold() in expected:
                        row["status"] = "UNKNOWN"
                    else:
                        row["status"] = "NOT_IN_LIST"
                    groups[identity.github_id].append((common, row))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        rows.append(row)

    for copies in groups.values():
        # A Git linked worktree shares a common directory; it is not an independent clone.
        if len({common for common, _ in copies}) > 1:
            for _, row in copies:
                row["possible_duplicate"] = True

    return {
        "scope": "direct_workspace_children",
        "catalog_may_be_incomplete": len(repositories) >= 1000 or len(catalog) != len(repositories),
        "historical_identity_verified": False,
        "unmatched_repositories": sorted(i.full_name for i in catalog.values() if i.github_id not in groups),
        "folders": rows,
        "requires_attention": any(
            row["possible_duplicate"] or row["status"] not in ("MATCHING_ORIGIN", "LINKED_WORKTREE") for row in rows
        ),
    }
