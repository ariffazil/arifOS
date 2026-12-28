#!/usr/bin/env python3
"""f6_witness.py — zero-flag, zero-quote interactive F6 MARUAH witness command.

Displays the frozen six-meter report, asks the human to type their own words
and press Enter, binds the exact displayed report hash, and records executor
metadata separately from the witness actor.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import f6_witness_review  # noqa: E402


def main() -> int:
    return f6_witness_review.interactive()


if __name__ == "__main__":
    raise SystemExit(main())
