#!/usr/bin/env python3
"""Hygiene gate — runtime state must never be tracked in a source repo.

Why this exists: arifOS published VAULT999 seal rows and personal notes because
they were committed BEFORE the matching .gitignore rule existed, and gitignore
never untracks. 262 such files sit across the 8 public federation repos.

Two classes, because one blunt rule would be wrong:

  A (hard)    runtime / private-shaped paths. Zero tolerance unless named in
              config/HYGIENE-LEDGER.json with a reason and an expiry date.
  B (ratchet) everything else that is tracked-but-ignored (mostly docs and
              config that are legitimately versioned but over-ignored).
              Fails only if the count grows past the recorded baseline.

CI therefore never asks a reviewer to triage 100 files at once: new runtime
state is refused immediately, and the legacy prose debt can only shrink.

Exit codes: 0 clean · 1 violation · 2 ledger/baseline unreadable.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

# Shape-based class A rules: a file matching these is machine output or
# personal state, not source.
CLASS_A_PATTERNS = [
    r"\.jsonl$",
    r"\.log$",
    r"\.db$",
    r"\.sqlite$",
    r"^memory/",
    r"^\.arifos/",
    r"^\.audit/",
    r"/ledger/",
    r"-report\.json$",
    r"^repo-inventory\.json$",
    r"^surface-evidence\.json$",
    r"^tests/.*/reports/",
    r"^tests/reports/",
]

LEDGER_DEFAULT = "config/HYGIENE-LEDGER.json"


def _tracked_but_ignored(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-i", "-c", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {proc.stderr.strip()}")
    return sorted(p for p in proc.stdout.split() if p)


def class_a_patterns(ledger: dict) -> list[str]:
    """Defaults plus whatever this repo declares in its own ledger.

    Each federation repo produces different machine output (GEOX renders PNGs,
    A-FORGE writes duty logs), so the repo-specific rules live in that repo's
    ledger while the script stays byte-identical across copies. A malformed
    extra raises instead of being skipped - a broken rule must not quietly
    widen the gate.
    """
    extras = ledger.get("class_a_extra", [])
    if not isinstance(extras, list):
        raise ValueError("class_a_extra must be a list of regex strings")
    patterns = CLASS_A_PATTERNS + [str(r) for r in extras]
    for pattern in patterns:
        re.compile(pattern)
    return patterns


def _is_class_a(path: str, patterns: list[str]) -> bool:
    return any(re.search(rule, path) for rule in patterns)


def load_ledger(repo_root: Path, name: str) -> dict:
    data = json.loads((repo_root / name).read_text(encoding="utf-8"))
    if "class_b_baseline" not in data or "known_runtime" not in data:
        raise ValueError(f"{name}: needs class_b_baseline and known_runtime")
    return data


def evaluate(repo_root: Path, ledger_name: str = LEDGER_DEFAULT, today: date | None = None) -> dict:
    """Return the verdict. Pure enough to test without touching git state."""
    today = today or date.today()
    tracked = _tracked_but_ignored(repo_root)
    ledger = load_ledger(repo_root, ledger_name)
    patterns = class_a_patterns(ledger)

    allowed = {e["path"]: e for e in ledger["known_runtime"]}
    hard, expired, class_b = [], [], []

    for path in tracked:
        if _is_class_a(path, patterns):
            entry = allowed.get(path)
            if entry is None:
                hard.append(path)
            elif date.fromisoformat(entry["expires"]) < today:
                expired.append(path)
        else:
            class_b.append(path)

    baseline = int(ledger["class_b_baseline"])
    stale_allow = sorted(set(allowed) - {p for p in tracked if _is_class_a(p, patterns)})
    b_grew = len(class_b) - baseline

    verdict = "PASS" if not (hard or expired or b_grew > 0) else "FAIL"
    return {
        "verdict": verdict,
        "tracked_total": len(tracked),
        "class_a_new": hard,
        "class_a_expired": expired,
        "class_a_allowlisted": sorted(allowed),
        "class_b_count": len(class_b),
        "class_b_baseline": baseline,
        "class_b_delta": b_grew,
        "allowlist_stale": stale_allow,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--ledger", default=LEDGER_DEFAULT)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    try:
        result = evaluate(Path(args.repo_root), args.ledger)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"HYGIENE GATE ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"HYGIENE GATE [{result['verdict']}] tracked-but-ignored={result['tracked_total']} "
            f"classB={result['class_b_count']}/{result['class_b_baseline']} "
            f"new_runtime={len(result['class_a_new'])} expired={len(result['class_a_expired'])}"
        )
        for p in result["class_a_new"]:
            print(f"  NEW RUNTIME STATE TRACKED: {p}  (untrack it, or ledger it with an expiry)")
        for p in result["class_a_expired"]:
            print(f"  LEDGER EXPIRED: {p}  (re-decide: untrack, or extend with a reason)")
        if result["class_b_delta"] > 0:
            print(f"  RATCHET GREW: class B +{result['class_b_delta']} past baseline")
        for p in result["allowlist_stale"]:
            print(f"  note: allowlist entry no longer tracked: {p}")

    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
