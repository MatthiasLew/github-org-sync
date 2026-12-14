from pathlib import Path

import pytest
from audit import run_local_git_tests


def test_audit_uses_a_fresh_directory_without_touching_siblings(tmp_path, monkeypatch):
    unrelated = tmp_path / "github-org-sync-audit"
    unrelated.mkdir()
    sentinel = unrelated / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    visited = []

    def fake_audit(path: Path) -> None:
        assert path.parent == tmp_path
        assert path.is_dir()
        assert path != unrelated
        assert path not in visited
        visited.append(path)
        (path / "audit.txt").write_text("audit", encoding="utf-8")

    monkeypatch.setattr(run_local_git_tests, "_run_audit", fake_audit)

    run_local_git_tests.main(tmp_path)
    run_local_git_tests.main(tmp_path)

    assert len(visited) == 2
    assert all(not path.exists() for path in visited)
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_audit_removes_only_its_directory_even_when_the_run_fails(tmp_path, monkeypatch):
    seen = []

    def fail_audit(path: Path) -> None:
        seen.append(path)
        (path / "audit.txt").write_text("audit", encoding="utf-8")
        raise RuntimeError("audit failed")

    monkeypatch.setattr(run_local_git_tests, "_run_audit", fail_audit)

    with pytest.raises(RuntimeError, match="audit failed"):
        run_local_git_tests.main(tmp_path)

    assert len(seen) == 1
    assert not seen[0].exists()
    assert tmp_path.is_dir()
