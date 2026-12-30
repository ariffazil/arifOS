"""Deploy main-only gate (2026-12-30).

Production ran 77ce8f1, a commit on an unmerged PR branch (#1175), because
deploy-release.sh recorded ahead_of_origin and built anyway. These tests pin the
gate that replaces "recorded, not blocked". Hermetic: throwaway git repos only,
no kernel, no network.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "scripts" / "deploy_main_gate.sh"
DEPLOY_RELEASE = REPO_ROOT / "scripts" / "deploy-release.sh"
DEPLOY_RUNTIME = REPO_ROOT / "scripts" / "deploy-to-runtime.sh"


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repos(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "main")
    _commit(work, "a")
    _commit(work, "b")
    _git(work, "push", "-q", "origin", "main")
    return origin, work


def _gate(work: Path, **env: str) -> subprocess.CompletedProcess[str]:
    e = {k: v for k, v in os.environ.items() if not k.startswith("DEPLOY_")}
    e.update(env)
    return subprocess.run(["bash", str(GATE), str(work)], env=e,
                          capture_output=True, text=True, check=False)


def _out(res: subprocess.CompletedProcess[str]) -> dict[str, str]:
    return dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)


def test_head_on_main_passes(repos):
    _, work = repos
    res = _gate(work)
    assert res.returncode == 0, res.stderr
    assert _out(res)["DEPLOY_GATE_ON_MAIN"] == "true"
    assert _out(res)["DEPLOY_GATE_OVERRIDE"] == "false"


def test_older_main_commit_passes_for_rollback(repos):
    _, work = repos
    _git(work, "checkout", "-q", "HEAD~1")
    assert _gate(work).returncode == 0


def test_unmerged_branch_commit_is_held(repos):
    """The 77ce8f1 case: a commit that exists only on a PR branch."""
    _, work = repos
    _git(work, "checkout", "-q", "-b", "pr-branch")
    _commit(work, "unmerged")
    _git(work, "push", "-q", "origin", "pr-branch")  # pushed, but not merged
    res = _gate(work)
    assert res.returncode == 1
    assert "888_HOLD" in res.stderr and "NOT on origin/main" in res.stderr


def test_local_only_commit_is_held(repos):
    _, work = repos
    _commit(work, "local-only")
    assert _gate(work).returncode == 1


def test_stale_local_ref_is_not_trusted(repos, tmp_path):
    """origin/main is fetched: a commit merged upstream after our last fetch passes."""
    origin, work = repos
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    new = _commit(other, "merged-upstream")
    _git(other, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q", str(origin), "main")
    _git(work, "checkout", "-q", new)  # local origin/main still points at the old tip
    assert _gate(work).returncode == 0


def test_fetch_failure_fails_closed(repos, tmp_path):
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    res = _gate(work)
    assert res.returncode == 1
    assert "cannot fetch origin/main" in res.stderr


def test_override_without_reason_is_refused(repos):
    _, work = repos
    _commit(work, "local-only")
    res = _gate(work, DEPLOY_ALLOW_UNMERGED="1")
    assert res.returncode == 1
    assert "without DEPLOY_UNMERGED_REASON" in res.stderr


def test_override_with_reason_passes_and_is_recorded(repos):
    _, work = repos
    _commit(work, "hotfix")
    res = _gate(work, DEPLOY_ALLOW_UNMERGED="1", DEPLOY_UNMERGED_REASON="F13 hotfix: live leak")
    assert res.returncode == 0
    out = _out(res)
    assert out["DEPLOY_GATE_ON_MAIN"] == "false"
    assert out["DEPLOY_GATE_OVERRIDE"] == "true"
    assert out["DEPLOY_GATE_OVERRIDE_REASON"] == "F13 hotfix: live leak"


def test_deploy_release_runs_gate_before_any_build_and_records_it():
    text = DEPLOY_RELEASE.read_text(encoding="utf-8")
    gate_at = text.index("deploy_main_gate.sh")
    assert gate_at < text.index("CLEAN-TREE GATE"), "main-only gate must run before the build steps"
    assert "local-first deploy is legitimate practice" not in text, "old record-only rationale must be gone"
    for field in ('"on_origin_main"', '"unmerged_override"', '"unmerged_override_reason"'):
        assert field in text, f"manifest must record {field}"


def test_deploy_to_runtime_runs_gate_and_refuses_dirty_tree():
    text = DEPLOY_RUNTIME.read_text(encoding="utf-8")
    assert "deploy_main_gate.sh" in text
    assert "deploying current working tree" not in text
