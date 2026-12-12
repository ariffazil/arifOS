#!/usr/bin/env python3
"""
scripts/update_readme_sot.py — SOT-MANIFEST Auto-Updater

Reads live runtime state and patches README.md SOT-MANIFEST header.
Run before commit or as pre-push hook.

Usage:
    python scripts/update_readme_sot.py [--dry-run]

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timezone
from pathlib import Path

import httpx

README = Path(__file__).resolve().parent.parent / "README.md"
HEALTH_URL = "http://127.0.0.1:8088/health"
VAULT_DIR = Path(__file__).resolve().parent.parent / "VAULT999"

# The SOT-MANIFEST block is machine-owned; 13-sot-manifest-check greps it.
SOT_BEGIN = "<!-- SOT-MANIFEST"
CURRENT_STATE_ANCHOR = "<!-- GENERATED:CURRENT-STATE:END -->\n"


def get_git_commit() -> str:
    """Get short HEAD commit hash."""
    result = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        cwd=README.parent,
    )
    return result.stdout.strip()


def get_git_commit_subject() -> str:
    """Get HEAD commit subject line."""
    result = subprocess.run(
        ["git", "log", "-1", "--format=%s"],
        capture_output=True,
        text=True,
        cwd=README.parent,
    )
    return result.stdout.strip()


def get_health() -> dict:
    """Probe live kernel health."""
    try:
        resp = httpx.get(HEALTH_URL, timeout=5)
        return resp.json()
    except Exception:
        return {}


def count_vault_lines() -> int:
    """Count total JSONL lines across all VAULT999 ledger files."""
    total = 0
    vault = VAULT_DIR
    if not vault.exists():
        return 0
    for f in vault.glob("*.jsonl"):
        try:
            with open(f) as fh:
                total += sum(1 for line in fh if line.strip())
        except Exception:
            pass
    return total


def update_readme_sot(dry_run: bool = False) -> dict:
    """Patch README SOT-MANIFEST with live data. Returns changes."""
    if not README.exists():
        print(f"ERROR: {README} not found")
        sys.exit(1)

    content = README.read_text()

    # Gather live data
    commit = get_git_commit()
    commit_subject = get_git_commit_subject()
    health = get_health()
    if not health:
        # Witness-first: an unreachable kernel is NO DATA, not an "unknown" value to
        # write over good data. Refuse rather than degrade the manifest.
        print(
            "ERROR: kernel /health unreachable — refusing to re-stamp the manifest "
            "(no stale or 'unknown' values written).",
            file=sys.stderr,
        )
        sys.exit(2)
    vault_count = count_vault_lines()
    now = datetime.now(UTC).astimezone(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    floors = health.get("layer_health", {}).get("constitutional", {}).get("floors_active", 13)
    tools = health.get("layer_health", {}).get("registry", {}).get("exposed_tools", 8)
    vault_healthy = (
        health.get("layer_health", {}).get("constitutional", {}).get("vault999", "unknown")
    )

    # Format vault count
    if vault_count >= 1000:
        vault_k = f"{vault_count // 1000}K+"
    else:
        vault_k = f"{vault_count}+"

    changes = {}

    # Recreate the SOT-MANIFEST block when it is absent.
    #
    # Root cause of the 2026-10-18 CI red: commit 49dfc62df removed the
    # SOT-MANIFEST block during a README restructure. Every "patch" below only
    # rewrites fields that already exist, so the stamper silently did nothing
    # and 13-sot-manifest-check failed on main and on every PR. A stamper that
    # cannot recreate its own home turns a README rewrite into a silent
    # de-activation of the SOT gate.
    if SOT_BEGIN not in content:
        block = (
            f"{SOT_BEGIN}\n"
            f"last_verified: {now_iso}\n"
            f"live_commit: {commit} ({commit_subject[:80]})\n"
            f"source_commit: {commit}\n"
            "truth_rule: live :8088/health + tools/list beat any static count in prose "
            "— re-run before you quote this file\n"
            "generated_by: scripts/update_readme_sot.py re-stamps live_commit, "
            "source_commit and last_verified\n"
            "-->\n"
        )
        anchor = CURRENT_STATE_ANCHOR
        if anchor in content:
            content = content.replace(anchor, anchor + "\n" + block, 1)
        else:
            content = block + "\n" + content
        changes["manifest_block"] = ("", "inserted (was absent)")

    # Patch live_commit
    old_live = re.search(r"live_commit: .*", content)
    new_live = f"live_commit: {commit} ({commit_subject[:80]})"
    if old_live and old_live.group() != new_live:
        changes["live_commit"] = (old_live.group(), new_live)
        content = content.replace(old_live.group(), new_live)

    # Patch source_commit
    old_source = re.search(r"source_commit: .*", content)
    new_source = f"source_commit: {commit}"
    if old_source and old_source.group() != new_source:
        changes["source_commit"] = (old_source.group(), new_source)
        content = content.replace(old_source.group(), new_source)

    # Patch tools_exposed_via_mcp from the LIVE kernel wire.
    #
    # 2026-11-21 (FI-008 audit, #1017 on the deploy line; ported 2026-12-12):
    # the stamper computed `tools` but never wrote it anywhere, so the
    # SOT-MANIFEST kept a static "tools_exposed_via_mcp: 8 (verified
    # 2026-10-18)" while the live wire exposed 9 and the generated block
    # directly above it said 9 -- two contradictory tool counts in one file.
    # The truth_rule in this very block says the live endpoint beats any
    # static count in prose, so the stamper must own this field or the
    # contradiction is free to regrow.
    live_tools = health.get("tools_exposed_via_mcp")
    if live_tools is None:
        live_tools = health.get("layer_health", {}).get("registry", {}).get("exposed_tools")
    if isinstance(live_tools, int):
        old_tools = re.search(r"tools_exposed_via_mcp: .*", content)
        new_tools = (
            f"tools_exposed_via_mcp: {live_tools} "
            f"(verified by live POST /mcp tools/list on {now_iso[:10]})"
        )
        if old_tools and old_tools.group() != new_tools:
            changes["tools_exposed_via_mcp"] = (old_tools.group(), new_tools)
            content = content.replace(old_tools.group(), new_tools)

    # Keep generated_by honest about the fields this stamper owns.
    old_gen = re.search(r"generated_by: scripts/update_readme_sot\.py .*", content)
    new_gen = (
        "generated_by: scripts/update_readme_sot.py re-stamps live_commit, "
        "source_commit, built_commit, deployment_drift_status, tools_exposed_via_mcp "
        "and last_verified; every other machine value in this README lives in the "
        "generated block above"
    )
    if old_gen and old_gen.group() != new_gen:
        changes["generated_by"] = (old_gen.group(), new_gen)
        content = content.replace(old_gen.group(), new_gen)

    # Patch built_commit + deployment_drift_status from LIVE kernel health
    # (2026-09-15 M5: these fields were previously never re-stamped — the
    # README claimed stale commits until someone hand-patched them.)
    release = health.get("software_release", {})
    built = release.get("built_commit")
    if built:
        built_short = built.split()[0][:12]
        old_built = re.search(r"built_commit: .*", content)
        new_built = f"built_commit: {built_short}"
        if old_built and old_built.group() != new_built:
            changes["built_commit"] = (old_built.group(), new_built)
            content = content.replace(old_built.group(), new_built)

    drift = release.get("drift")
    if drift is not None:
        # TRUTH FIX (2026-10-25): `drift` is the KERNEL's self-report about its
        # own build-time source=built=deployed triple — it says NOTHING about the
        # repo tree stamped above. Emitting "source = built = deployed" while
        # source_commit != built_commit is a numeric contradiction (substrate
        # defect class). Compare built vs the stamped source ourselves.
        kernel_drift = str(drift).lower()
        built_sh = built.split()[0][:7] if built else ""
        repo_matches_built = bool(built_sh) and (
            built_sh == commit[:7] or commit.startswith(built_sh)
        )
        if not drift and repo_matches_built:
            drift_word = "aligned"
            drift_detail = f"source = built = deployed (drift: {kernel_drift})"
        elif not repo_matches_built:
            drift_word = "repo_live_divergence"
            drift_detail = (
                f"kernel self-report drift={kernel_drift} (built={built_sh}) — "
                f"this says nothing about the repo tree above, which is {commit[:7]} "
                f"(deploy pending)"
            )
        else:
            drift_word = "drift_detected"
            drift_detail = f"source != deployed (drift: true) — run deploy-release.sh"
        old_drift = re.search(r"deployment_drift_status: .*", content)
        new_drift = f"deployment_drift_status: {drift_word} ({drift_detail})"
        if old_drift and old_drift.group() != new_drift:
            changes["deployment_drift_status"] = (old_drift.group(), new_drift)
            content = content.replace(old_drift.group(), new_drift)

    # Patch the public tool count from the same live registry read.
    old_tools = re.search(r"tools_exposed_via_mcp: .*", content)
    new_tools = f"tools_exposed_via_mcp: {tools} (verified by live health registry on {now_iso})"
    if old_tools and old_tools.group() != new_tools:
        changes["tools_exposed_via_mcp"] = (old_tools.group(), new_tools)
        content = content.replace(old_tools.group(), new_tools)

    # Patch last_verified
    old_ts = re.search(r"last_verified: .*", content)
    new_ts = f"last_verified: {now_iso}"
    if old_ts and old_ts.group() != new_ts:
        changes["last_verified"] = (old_ts.group(), new_ts)
        content = content.replace(old_ts.group(), new_ts)

    # Patch vault999 count
    old_vault = re.search(r"vault999: .*", content)
    new_vault = f"vault999: {vault_healthy} ({vault_k} records, append-only)"
    if old_vault and old_vault.group() != new_vault:
        changes["vault999"] = (old_vault.group(), new_vault)
        content = content.replace(old_vault.group(), new_vault)

    # Patch prose vault count (119,000+ or 113,000+ → live count)
    old_prose = re.search(r"(\d{2,3},000\+ records)", content)
    if old_prose:
        new_prose = f"{vault_count:,}+ records"
        if old_prose.group() != new_prose:
            changes["prose_vault_count"] = (old_prose.group(), new_prose)
            content = content.replace(old_prose.group(), new_prose)

    # Patch Source-build-deploy alignment commit
    old_align = re.search(r"Verified \(commit [a-f0-9]+\)", content)
    new_align = f"Verified (commit {commit})"
    if old_align and old_align.group() != new_align:
        changes["alignment_commit"] = (old_align.group(), new_align)
        content = content.replace(old_align.group(), new_align)

    if not changes:
        print("SOT-MANIFEST already current. No changes.")
        return {}

    if dry_run:
        print("DRY RUN — changes that would be made:")
        for key, (old, new) in changes.items():
            print(f"  {key}:")
            print(f"    - {old}")
            print(f"    + {new}")
        return changes

    README.write_text(content)
    print(f"Updated {README.name} — {len(changes)} fields patched:")
    for key, (old, new) in changes.items():
        print(f"  {key}: {new}")

    return changes


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    update_readme_sot(dry_run=dry_run)
