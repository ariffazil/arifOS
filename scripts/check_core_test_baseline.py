#!/usr/bin/env python3
"""Ratchet for the six core test files. Fails on anything worse than the recorded baseline.

usage: check_core_test_baseline.py <junit.xml> <baseline.json>

Fails when: junit is missing/empty, a collection error exists, a failing test is not listed as known,
skips exceed the baseline, or fewer tests ran than the baseline total. Known failures stay visible: they
are printed every run with their reason. Improving the baseline (fewer known failures or skips) is
reported so the file can be tightened.
"""
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main(junit_path: str, baseline_path: str) -> int:
    junit, base = Path(junit_path), json.loads(Path(baseline_path).read_text())
    if not junit.exists():
        print("FAIL: no junit output; pytest did not get as far as running tests")
        return 1
    root = ET.parse(junit).getroot()
    cases = list(root.iter("testcase"))
    failed, skipped, errors = [], 0, []
    for c in cases:
        name = f"{c.get('classname', '').replace('.', '/')}.py::{c.get('name')}"
        if c.find("failure") is not None:
            failed.append(name)
        if c.find("error") is not None:
            errors.append(name)
        if c.find("skipped") is not None:
            skipped += 1
    known = base["known_failures"]
    new_failures = [f for f in failed if f not in known]
    fixed = [k for k in known if k not in failed]
    print(f"core tests: {len(cases)} ran, {len(failed)} failed, {skipped} skipped, {len(errors)} errors "
          f"(baseline: {base['total']} ran, {len(known)} known failures, <= {base['max_skips']} skips)")
    for k, why in known.items():
        print(f"  known failure {'(now PASSING - tighten the baseline)' if k in fixed else ''}: {k} :: {why}")
    bad = []
    if errors:
        bad.append(f"errors: {errors}")
    if new_failures:
        bad.append(f"new failures: {new_failures}")
    if skipped > base["max_skips"]:
        bad.append(f"skips {skipped} > baseline {base['max_skips']}")
    if len(cases) < base["total"]:
        bad.append(f"only {len(cases)} tests ran, baseline {base['total']}")
    if bad:
        print("FAIL: " + "; ".join(bad))
        return 1
    print("OK: no regression against the recorded baseline")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
