"""deployed_reachable must mean "a copy exists off this machine", not "some local branch has it".

Regression for 2026-12-13: live build 60da61e lived on two local branches only. The old
`git branch -a --contains` check reported it reachable, so Observatory showed drift 0/9
while the running code had zero remote copies.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from arifosmcp.runtime.deployment_identity import canonical_identity


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture()
def repo_with_remote(tmp_path: Path):
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "remote", "add", "origin", str(bare))
    (work / "a.txt").write_text("a")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "main")
    return work


def _identity(work: Path, sha: str, tmp_path: Path) -> dict:
    stamp = tmp_path / "stamp"
    stamp.write_text(sha)
    return canonical_identity(repo_root=str(work), stamp_path=str(stamp), use_cache=False)


def test_local_only_commit_is_not_reachable(repo_with_remote: Path, tmp_path: Path):
    work = repo_with_remote
    (work / "b.txt").write_text("b")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-q", "-m", "local only")
    _git(work, "branch", "deploy/local")
    sha = _git(work, "rev-parse", "HEAD")

    ident = _identity(work, sha, tmp_path)

    assert ident["deployed_reachable"] is False
    assert ident["drift"]["identity_drift"] is True


def test_pushed_commit_is_reachable(repo_with_remote: Path, tmp_path: Path):
    work = repo_with_remote
    (work / "b.txt").write_text("b")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-q", "-m", "pushed")
    _git(work, "push", "-q", "origin", "main")
    sha = _git(work, "rev-parse", "HEAD")

    ident = _identity(work, sha, tmp_path)

    assert ident["deployed_reachable"] is True


def test_same_machine_remote_does_not_count(repo_with_remote: Path, tmp_path: Path):
    """A remote that is a path on this box (runtime / vps-mirror) is not an off-box copy."""
    work = repo_with_remote
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
    _git(work, "remote", "add", "vps-mirror", str(mirror))
    (work / "c.txt").write_text("c")
    _git(work, "add", "c.txt")
    _git(work, "commit", "-q", "-m", "mirror only")
    _git(work, "push", "-q", "vps-mirror", "main")
    sha = _git(work, "rev-parse", "HEAD")

    ident = _identity(work, sha, tmp_path)

    assert ident["deployed_reachable"] is False
