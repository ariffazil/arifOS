#!/usr/bin/env python3
"""Derive the wheel version from the commit being built, so artifact metadata cannot drift from source.

Found 2026-12-13 (FI-002 triad audit): pyproject.toml carried a hand-written version
"1!2026.12.09+dfdf75cf5" while the running code was built from 44b4dc3 — wheel name, dist-info and
release manifest all named a commit that was not the one deployed.

Format (PEP 440, epoch preserved so upgrade ordering never regresses):  <epoch>!YYYY.MM.DD+g<sha7>
  derive_build_version.py <sha7> [YYYY-MM-DD]          -> prints the version
  derive_build_version.py --apply <dir> <version>      -> rewrites version in <dir>/pyproject.toml (and the
                                                          static MCP server.json when it carries the same old string)
Never edits the working tree it is run from: deploy-release.sh applies it to a `git archive` copy.
"""
from __future__ import annotations

import importlib.metadata
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from packaging.version import Version

EPOCH = 1
_SHA = re.compile(r"[0-9a-f]{7,40}")
_VER_LINE = re.compile(r'(?m)^version = "([^"\n]*)"$')


def derive(sha: str, day: str | None = None, epoch: int = EPOCH, *, minimum_version: str | None = None) -> str:
    sha = sha.strip().lower()
    if not _SHA.fullmatch(sha):
        raise ValueError(f"not a git sha: {sha!r}")
    d = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    y, m, dd = (int(x) for x in d.split("-"))
    candidate = f"{epoch}!{y}.{m:02d}.{dd:02d}+g{sha[:7]}"
    if minimum_version is not None and Version(candidate) < Version(minimum_version):
        raise ValueError(f"candidate below installed version: {candidate} < {minimum_version}")
    return candidate


def _installed_version() -> str | None:
    try:
        return importlib.metadata.version("arifos")
    except importlib.metadata.PackageNotFoundError:
        return None


def apply(directory: Path, version: str) -> str:
    """Rewrite the version in a build copy. Returns the previous version. Raises if pyproject has no version line."""
    from packaging.version import Version  # validates PEP 440 before anything is written

    Version(version)
    pp = directory / "pyproject.toml"
    text = pp.read_text()
    m = _VER_LINE.search(text)
    if not m:
        raise RuntimeError("pyproject.toml has no top-level version line")
    old = m.group(1)
    pp.write_text(_VER_LINE.sub(f'version = "{version}"', text, count=1))
    sj = directory / "static" / ".well-known" / "mcp" / "server.json"
    if sj.exists():
        raw = sj.read_text()
        if old in raw:
            sj.write_text(raw.replace(f'"version": "{old}"', f'"version": "{version}"'))
            json.loads(sj.read_text())  # still valid JSON or we fail the build
    return old


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--apply":
        if len(argv) != 3:
            print("usage: --apply <dir> <version>", file=sys.stderr)
            return 2
        print(apply(Path(argv[1]), argv[2]))
        return 0
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    print(derive(argv[0], argv[1] if len(argv) > 1 else None, minimum_version=_installed_version()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
