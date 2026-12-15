"""Gate conformance for scripts/ci/hygiene_gate.py (P2).

Rule B shape: this change to CI must carry its own proof — something that fails
before it and passes after. Here the proof is that the gate is RED-CAPABLE: a
planted tracked-but-ignored runtime file must be refused, in a scratch repo, so
no test mutates the arifOS tree.

Also proven: an expired ledger entry fails, the class B ratchet only ratchets
downward, and an unreadable ledger fails closed instead of passing.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ci"))

import hygiene_gate as hg  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
LEDGER = REPO_ROOT / "config" / "HYGIENE-LEDGER.json"


def _scratch_repo(tmp_path: Path, gitignore: str, tracked: list[tuple[str, bool]]) -> Path:
    """A throwaway repo. tracked entries are (path, force_add)."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    run("init", "-q")
    run("config", "user.email", "gate-test@example.invalid")
    run("config", "user.name", "gate-test")
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    for rel, force in tracked:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"row": 1}\n', encoding="utf-8")
        run("add", *(["-f"] if force else []), rel)
    (repo / "config").mkdir(exist_ok=True)
    yield_ledger = {
        "class_b_baseline": 0,
        "known_runtime": [],
    }
    (repo / "config" / "HYGIENE-LEDGER.json").write_text(json.dumps(yield_ledger), encoding="utf-8")
    run("add", ".gitignore", "config/HYGIENE-LEDGER.json")
    run("commit", "-qm", "fixture")
    return repo


def test_ships_green_on_arifOS():
    """The merged state must pass, or the gate would be born red."""
    assert LEDGER.is_file(), f"missing {LEDGER}"
    result = hg.evaluate(REPO_ROOT)
    assert result["verdict"] == "PASS", result


def test_no_runtime_state_is_tracked_in_arifOS():
    result = hg.evaluate(REPO_ROOT)
    assert result["class_a_new"] == []
    assert result["class_a_expired"] == []


def test_planted_runtime_file_goes_red(tmp_path: Path):
    """The defect this gate exists to catch: a .jsonl forced into the index."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="*.jsonl\n",
        tracked=[("ledger/vault_seals.jsonl", True), ("keep.py", False)],
    )
    result = hg.evaluate(repo)
    assert result["verdict"] == "FAIL"
    assert "ledger/vault_seals.jsonl" in result["class_a_new"]


def test_allowlisting_without_expiry_does_not_silence_it(tmp_path: Path):
    """An expired entry must fail again on its own — no silent permanence."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="*.jsonl\n",
        tracked=[("ledger/vault_seals.jsonl", True)],
    )
    ledger = repo / "config" / "HYGIENE-LEDGER.json"
    ledger.write_text(
        json.dumps(
            {
                "class_b_baseline": 0,
                "known_runtime": [
                    {"path": "ledger/vault_seals.jsonl", "expires": "2020-01-01"}
                ],
            }
        ),
        encoding="utf-8",
    )
    result = hg.evaluate(repo, today=date(2026, 12, 15))
    assert result["verdict"] == "FAIL"
    assert result["class_a_expired"] == ["ledger/vault_seals.jsonl"]


def test_fresh_expiry_does_go_green(tmp_path: Path):
    """Positive control: the expiry path must not be always-red."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="*.jsonl\n",
        tracked=[("ledger/vault_seals.jsonl", True)],
    )
    ledger = repo / "config" / "HYGIENE-LEDGER.json"
    ledger.write_text(
        json.dumps(
            {
                "class_b_baseline": 0,
                "known_runtime": [
                    {"path": "ledger/vault_seals.jsonl", "expires": "2027-03-15"}
                ],
            }
        ),
        encoding="utf-8",
    )
    result = hg.evaluate(repo, today=date(2026, 12, 15))
    assert result["verdict"] == "PASS"


def test_class_b_ratchet_blocks_growth(tmp_path: Path):
    repo = _scratch_repo(
        tmp_path,
        gitignore="*.md\n",
        tracked=[("docs/legacy.md", True), ("docs/another.md", True)],
    )
    (repo / "config" / "HYGIENE-LEDGER.json").write_text(
        json.dumps({"class_b_baseline": 1, "known_runtime": []}), encoding="utf-8"
    )
    result = hg.evaluate(repo)
    assert result["verdict"] == "FAIL"
    assert result["class_b_delta"] == 1


def test_shrinking_class_b_is_allowed(tmp_path: Path):
    """The ratchet must reward cleanup, not demand a ledger edit per removal."""
    repo = _scratch_repo(tmp_path, gitignore="*.md\n", tracked=[("docs/legacy.md", True)])
    (repo / "config" / "HYGIENE-LEDGER.json").write_text(
        json.dumps({"class_b_baseline": 5, "known_runtime": []}), encoding="utf-8"
    )
    assert hg.evaluate(repo)["verdict"] == "PASS"


def test_unreadable_ledger_fails_closed(tmp_path: Path):
    repo = _scratch_repo(tmp_path, gitignore="*.jsonl\n", tracked=[])
    (repo / "config" / "HYGIENE-LEDGER.json").write_text("{ not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        hg.evaluate(repo)


def test_ledger_schema_must_name_both_keys(tmp_path: Path):
    repo = _scratch_repo(tmp_path, gitignore="*.jsonl\n", tracked=[])
    (repo / "config" / "HYGIENE-LEDGER.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        hg.evaluate(repo)


def test_gate_can_go_red_on_the_real_repo(tmp_path: Path):
    """Mutation guard for this suite itself: a planted runtime row must be caught."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="/var/*.jsonl\n",
        tracked=[("var/accidental_seal.jsonl", True)],
    )
    assert hg.evaluate(repo)["class_a_new"] == ["var/accidental_seal.jsonl"]


def test_repo_specific_extra_rule_goes_red(tmp_path: Path):
    """class_a_extra lets each repo ban its own machine output shape."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="/data/renders/\n",
        tracked=[("data/renders/panel-20260712.png", True)],
    )
    ledger = repo / "config" / "HYGIENE-LEDGER.json"
    ledger.write_text(
        json.dumps(
            {
                "class_b_baseline": 0,
                "known_runtime": [],
                "class_a_extra": [r"^data/renders/.*\.png$"],
            }
        ),
        encoding="utf-8",
    )
    result = hg.evaluate(repo)
    assert result["verdict"] == "FAIL"
    assert result["class_a_new"] == ["data/renders/panel-20260712.png"]


def test_extra_without_a_rule_does_not_widen_silently(tmp_path: Path):
    """Positive control: no extras means the shared defaults only."""
    repo = _scratch_repo(
        tmp_path,
        gitignore="/data/renders/\n",
        tracked=[("data/renders/panel-20260712.png", True)],
    )
    result = hg.evaluate(repo)
    assert result["class_a_new"] == []


def test_malformed_extra_fails_closed(tmp_path: Path):
    """A broken regex must raise, never be skipped into a wider gate."""
    repo = _scratch_repo(tmp_path, gitignore="*.jsonl\n", tracked=[])
    ledger = repo / "config" / "HYGIENE-LEDGER.json"
    ledger.write_text(
        json.dumps(
            {"class_b_baseline": 0, "known_runtime": [], "class_a_extra": ["^([unclosed"]}
        ),
        encoding="utf-8",
    )
    with pytest.raises(re.error):
        hg.evaluate(repo)


def test_extra_must_be_a_list(tmp_path: Path):
    repo = _scratch_repo(tmp_path, gitignore="*.jsonl\n", tracked=[])
    ledger = repo / "config" / "HYGIENE-LEDGER.json"
    ledger.write_text(
        json.dumps({"class_b_baseline": 0, "known_runtime": [], "class_a_extra": "oops"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        hg.evaluate(repo)
