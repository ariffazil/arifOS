#!/usr/bin/env python3
"""Fail when a scheduled job executes a file that does not exist.

Found 2026-12-13 (FI-002 triad audit): the */30 observatory cron ran /opt/arifos/app/scripts/emit_observatory_honest.py,
a file that was never in git main. A rsync of origin/main removed it; every run since exited 2 and the public
projection froze while still looking "fresh". A deploy that restarts the kernel must also prove that what cron
executes still exists.

  verify_cron_dependencies.py            reads `crontab -l` (root)
  verify_cron_dependencies.py --file F   reads crontab text from F (tests)
Exit 0 all referenced scripts exist · 2 at least one missing · 3 crontab unreadable (never a silent pass).
Prints names of paths only. Scope: absolute *.py / *.sh paths outside /var/log and /dev.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

_PATH = re.compile(r"(?<![\w./-])(/(?:[\w.+-]+/)*[\w.+-]+\.(?:py|sh))(?![\w/-])")
_IGNORE_PREFIX = ("/var/log/", "/dev/")


def referenced_paths(crontab_text: str) -> list[str]:
    out: list[str] = []
    for line in crontab_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # shell quote-concatenation ("/root/.acme.sh"/acme.sh) is one path: drop quotes before matching
        for p in _PATH.findall(s.replace('"', "").replace("'", "")):
            if not p.startswith(_IGNORE_PREFIX) and p not in out:
                out.append(p)
    return out


def check(crontab_text: str) -> tuple[list[str], list[str]]:
    paths = referenced_paths(crontab_text)
    missing = [p for p in paths if not os.path.exists(p)]
    return paths, missing


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["--file"]:
            text = open(argv[1]).read()
        else:
            r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                print(f"UNKNOWN: crontab unreadable rc={r.returncode}")
                return 3
            text = r.stdout
    except Exception as e:  # unreadable source is never PASS
        print(f"UNKNOWN: {type(e).__name__}")
        return 3
    paths, missing = check(text)
    for p in paths:
        print(("MISSING " if p in missing else "ok      ") + p)
    print(f"cron dependencies: {len(paths)} referenced, {len(missing)} missing")
    return 2 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
