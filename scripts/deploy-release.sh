#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════════
# deploy-release.sh — arifOS Release 1: Runtime Truth
# ═══════════════════════════════════════════════════════════════════════════════
#
# 1. Build immutable wheel from source
# 2. Install into /opt/arifos/venv (production venv only)
# 3. Remove stale global install from /usr/local/lib/.../dist-packages/
# 4. Verify import path resolves to venv, not global
# 5. Write release manifest for boot attestation
# 6. Restart arifOS service
# 7. Verify health with runtime alignment check
#
# DITEMPA BUKAN DIBERI — Truth is forged, not assumed.

set -euo pipefail

# ── DP-C: deploy mutual exclusion (2026-10-15) ───────────────────────
# On 2026-10-15 two agents each ran build+install into $ACTIVE_VENV
# within 3 minutes of each other. BUILD_DIR is PID-scoped so the builds
# did not collide — but `pip install` into the SHARED venv and the
# arifOS restart did, and neither agent knew the other existed. This
# lock makes a second concurrent deploy WAIT rather than interleave.
#
# Fail-CLOSED with a timeout: refusing is the safe answer for a
# production venv, but a wedged lock must never block deploys forever,
# so we wait a bounded time and then exit with a distinct code.
# Exit 3 == "another deploy owns the venv", not "deploy failed".
DEPLOY_LOCK="${TMPDIR:-/tmp}/arifos-deploy.lock"
LOCK_WAIT_SECS="${ARIFOS_DEPLOY_LOCK_WAIT:-300}"
if command -v flock >/dev/null 2>&1; then
	exec 9>"$DEPLOY_LOCK"
	if ! flock -w "$LOCK_WAIT_SECS" 9; then
		echo "FATAL: another deploy holds $DEPLOY_LOCK (waited ${LOCK_WAIT_SECS}s)." >&2
		echo "       If you are certain none is running: rm -f $DEPLOY_LOCK" >&2
		exit 3
	fi
	echo "✓ deploy lock acquired ($DEPLOY_LOCK)"
else
	echo "⚠️  flock unavailable — proceeding WITHOUT mutual exclusion." >&2
fi

# ── DP-D: dirty-tree refusal (2026-11-11) ───────────────────────────
# The 22:36 deploy shipped 8 uncommitted files (content_parity MISMATCH,
# 7 changed files) — production ran bytes no commit could name. Refuse a
# dirty tracked tree by default, BEFORE the lease is taken, so a refused
# deploy strands nothing. Escape hatch for deliberate canary deploys:
# ARIFOS_DEPLOY_ALLOW_DIRTY=1 (the decision lands on the operator).
# v1 scope: tracked modifications; untracked strays stay visible via the
# git status printed in the refusal output.
if [ -z "${ARIFOS_DEPLOY_ALLOW_DIRTY:-}" ] && ! git -C /root/arifOS diff --quiet; then
	echo "888_HOLD: DIRTY_WORKING_TREE — uncommitted tracked changes would ship to production." >&2
	git -C /root/arifOS status --porcelain >&2
	echo "Commit them, or set ARIFOS_DEPLOY_ALLOW_DIRTY=1 to deploy dirty deliberately." >&2
	exit 4
fi

# ── deployment lease convergence (P0 complete mediation, 2026-10-26) ──────────
# This script mutates the production runtime, so it takes the SAME lease that
# `make deploy-local` takes. Two writers that share one lease serialise; two
# writers with two private locks do not. Refuses rather than interleaves.
_ARIFOS_PY="${ARIFOS_PYTHON:-/opt/arifos/current/venv/bin/python}"
_ARIFOS_LEASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy_lease.py"
_ARIFOS_SHA="$(git -C /root/arifOS rev-parse HEAD 2>/dev/null || echo unknown)"
# DP-E (2026-11-11): acquire and release must reassemble one identity. The
# old defaults diverged (acquire "manual-<ts>" vs release "manual"), so an
# unset DEPLOY_SESSION guaranteed HOLD_NOT_OWNER on the release path.
_LEASE_ACTOR="${DEPLOY_ACTOR:-$(whoami)}"
_LEASE_SESSION="${DEPLOY_SESSION:-manual-$(date -u +%Y%m%dT%H%M%SZ)}"
if ! "$_ARIFOS_PY" "$_ARIFOS_LEASE" acquire --actor "$_LEASE_ACTOR" \
	--session "$_LEASE_SESSION" \
	--base "$_ARIFOS_SHA" --candidate "$_ARIFOS_SHA" --ttl "${DEPLOY_LEASE_TTL:-1800}" >/dev/null; then
	echo "888_HOLD: HOLD_CONCURRENT_DEPLOY — another deployment owns production; nothing was written" >&2
	exit 3
fi
_arifos_release_lease() {
	local rc=$?
	trap - EXIT INT TERM
	if [ -z "${_ARIFOS_LEASE_RELEASED:-}" ]; then
		"$_ARIFOS_PY" "$_ARIFOS_LEASE" release --actor "$_LEASE_ACTOR" \
			--session "$_LEASE_SESSION" --receipt "${0##*/}-trap" >/dev/null 2>&1 ||
			echo "WARNING: lease release failed (trap); run scripts/deploy_lease.py status" >&2
	fi
	exit "$rc"
}
trap _arifos_release_lease EXIT INT TERM

SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SELF_DIR/.." && pwd)"
# ONE_ORIGIN (2026-09-16): the production venv lives at
# /opt/arifos/current/venv — the ONLY legal runtime origin. Legacy
# /opt/arifos/venv is a compat symlink for sibling services.
ACTIVE_VENV="/opt/arifos/current/venv"
VENV_PYTHON="$ACTIVE_VENV/bin/python"
VENV_PIP="$ACTIVE_VENV/bin/pip"
SERVICE_NAME="arifos.service"
RELEASE_DIR="/opt/arifos/releases"
STAMP_FILE="$RELEASE_DIR/deployed-commit"
BUILD_DIR="/tmp/arifos-build-$$"

# Real site-packages ROOT (sysconfig), not the arifosmcp package dir —
# the 2026-09-16 audit found the old cleanup computed the package dir,
# so editable/.pth removal had been a silent no-op for weeks.
SITE_PKG_ROOT="$(cd / && "$VENV_PYTHON" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || echo "$ACTIVE_VENV/lib/python3.13/site-packages")"

GIT_COMMIT="$(cd "$REPO_DIR" && git rev-parse --short=7 HEAD 2>/dev/null || echo "unknown")"
BUILD_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# ── Origin visibility (2026-09-29, audit item #16) ───────────────────
# deploy-local guards HEAD == origin/main; this path did not, so a release
# could be built from commits that exist only on this machine — making the
# deployed artifact unreconstructable from the remote.
#
# ── Step 0a: MAIN-ONLY GATE (fail-closed, 2026-12-30) ────────────────
# "Recorded, not blocked" is how 77ce8f1 — a commit on an unmerged PR branch
# (#1175) — became production while /health said deployment=aligned. Recording
# is not a gate. HEAD must now be on a freshly fetched origin/main. Override is
# F13-only, needs a reason, and lands in the manifest (scripts/deploy_main_gate.sh).
if ! _GATE_OUT="$(bash "$REPO_DIR/scripts/deploy_main_gate.sh" "$REPO_DIR")"; then
	exit 1
fi
DEPLOY_GATE_ON_MAIN=false DEPLOY_GATE_OVERRIDE=false _GATE_REASON=""
while IFS= read -r _gl; do
	case "$_gl" in
	DEPLOY_GATE_ON_MAIN=*) DEPLOY_GATE_ON_MAIN="${_gl#*=}" ;;
	DEPLOY_GATE_OVERRIDE=*) DEPLOY_GATE_OVERRIDE="${_gl#*=}" ;;
	DEPLOY_GATE_OVERRIDE_REASON=*) _GATE_REASON="${_gl#*=}" ;;
	esac
done <<<"$_GATE_OUT"
[ "$DEPLOY_GATE_ON_MAIN" = "true" ] || DEPLOY_GATE_ON_MAIN=false
[ "$DEPLOY_GATE_OVERRIDE" = "true" ] || DEPLOY_GATE_OVERRIDE=false
DEPLOY_GATE_OVERRIDE_REASON="$(_R="$_GATE_REASON" python3 -c 'import json,os; print(json.dumps(os.environ["_R"]))')"
ORIGIN_COMMIT="$(cd "$REPO_DIR" && git rev-parse --short=7 origin/main 2>/dev/null || echo "unknown")"
AHEAD_OF_ORIGIN="$(cd "$REPO_DIR" && git rev-list --count origin/main..HEAD 2>/dev/null || echo "-1")"

# ── S5 deploy-honesty: dirty-tree capture (flag + record, NOT abort) ─
# 2026-09-23: the git stamp is commit-only, but the wheel builds from the
# WORKING TREE — concurrent lanes leave uncommitted deltas that ship in
# the wheel while the stamp claims a clean commit (F2 omission hole).
# Capture the dirty state BEFORE the build and record it in the manifest.
GIT_DIRTY_FILES="$(git -C "$REPO_DIR" status --porcelain 2>/dev/null || true)"
if [ -n "$GIT_DIRTY_FILES" ]; then
	GIT_DIRTY="true"
	GIT_DIRTY_COUNT="$(printf '%s\n' "$GIT_DIRTY_FILES" | wc -l | tr -d ' ')"
	GIT_DIRTY_JSON="$(printf '%s\n' "$GIT_DIRTY_FILES" | python3 -c 'import sys, json; print(json.dumps([line[3:] for line in sys.stdin.read().splitlines()]))')"
	echo "⚠️  WARNING: wheel built from DIRTY tree — git stamp is commit-only; content includes uncommitted deltas ($GIT_DIRTY_COUNT files):"
	printf '%s\n' "$GIT_DIRTY_FILES"
	echo ""
else
	GIT_DIRTY="false"
	GIT_DIRTY_COUNT="0"
	GIT_DIRTY_JSON="[]"
fi

# ── Step 0: CLEAN-TREE GATE (fail-closed) ────────────────────────────
# 2026-09-29 (333-AGI, referential-integrity audit item #15/#16).
# The capture above was flag-only: it recorded dirty=true and then built
# anyway. That is how the ac054a5 production wheel came to contain four
# uncommitted files — live code that existed in no commit, so the release
# was identifiable only by content_sha256 and `source == built == deployed`
# could never be truthfully asserted. Doctrine said "stamp honestly";
# the institution needed "refuse to ship". Escape hatch is explicit and
# leaves an audit line, because a dirty build is never the default path.
if [ "$GIT_DIRTY" = "true" ] && [ "${DEPLOY_ALLOW_DIRTY:-0}" != "1" ]; then
	echo "❌ 888_HOLD: refusing to build from a DIRTY tree ($GIT_DIRTY_COUNT uncommitted paths)."
	echo "   A dirty build produces an artifact reproducible from no commit, which makes"
	echo "   release_id a name that does not designate the running artifact (F2)."
	printf '%s\n' "$GIT_DIRTY_FILES" | sed 's/^/     /'
	echo "   Commit or stash the in-flight work first. If another lane owns it, wait for that lane."
	echo "   Override (audited, discouraged): DEPLOY_ALLOW_DIRTY=1 $0"
	exit 1
fi
if [ "$GIT_DIRTY" = "true" ]; then
	echo "⚠️  DEPLOY_ALLOW_DIRTY=1 — building from a dirty tree by explicit override; manifest will record dirty=true"
fi

# ── Step 0b: LINEAGE GATE (fail-closed) ──────────────────────────────
# 2026-10-15 (333-AGI, coordination loop e-87ab39b5). A deploy from a
# divergent line that lacks the currently-deployed commits silently
# REGRESSES production: live fixes vanish while every individual commit
# still looks legitimate. If the commit in deployed-commit is not an
# ancestor of what we are about to build, the running kernel's lineage
# goes backwards (F2). Fix: merge/rebase onto origin/main first. Escape
# hatch is explicit and leaves an audit line.
if [ -s "$STAMP_FILE" ]; then
	DEPLOYED_LINEAGE="$(head -c 40 "$STAMP_FILE" | tr -d '[:space:]')"
	if ! git -C "$REPO_DIR" merge-base --is-ancestor "$DEPLOYED_LINEAGE" "$GIT_COMMIT" 2>/dev/null; then
		echo "❌ 888_HOLD: refusing to build — DEPLOYED LINEAGE REGRESSION."
		echo "   deployed-commit=$DEPLOYED_LINEAGE is NOT an ancestor of build commit $GIT_COMMIT."
		echo "   Deploying this would silently revert everything the deployed lineage carries"
		echo "   (e.g. live fixes that exist only on the deployed line)."
		echo "   Fix: merge/rebase onto origin/main (contains $DEPLOYED_LINEAGE), then deploy."
		if [ "${DEPLOY_ALLOW_DIVERGENT:-0}" != "1" ]; then
			exit 1
		fi
		echo "⚠️  DEPLOY_ALLOW_DIVERGENT=1 — lineage regression by explicit override; manifest will record it"
	fi
fi

echo "═══ arifOS Release 1 — Runtime Truth ═══"
echo "  Source:     $REPO_DIR"
echo "  Commit:     $GIT_COMMIT"
echo "  Build time: $BUILD_TS"
echo ""

# ── Step 0.5: immutability cycle (F13 zen pass 2026-11-03) ─────────────
# The production tree is chattr +i hardened; this script must rm build/
# and rewrite the .git_commit markers. Before 2026-11-03 it did NOT own
# that cycle and deploys died mid-flight on EPERM (measured twice today).
# git-lane owns .git; this helper owns the WORKING TREE nodes below and
# relocks them via EXIT trap no matter how this script ends.
if [ -r "$SELF_DIR/immutability_cycle.sh" ]; then
	# shellcheck disable=SC1091
	source "$SELF_DIR/immutability_cycle.sh"
	immutability_unlock \
		"$REPO_DIR" \
		"$REPO_DIR/build" \
		"$REPO_DIR/arifos.egg-info" \
		"$REPO_DIR/.git_commit" \
		"/opt/arifos/app/.git_commit"
	# DP-F2 (2026-11-17, 333-AGI): immutability_unlock arms ITS OWN EXIT trap
	# (relock), which REPLACES _arifos_release_lease as the EXIT handler — so
	# every failure path after step 0.5 leaked the deploy lease for its full
	# TTL (measured: dl-18254bcc99ca acquired 05:37:54Z, no RELEASED event,
	# blocked the next deploy for 30 min). Run BOTH handlers: relock first
	# (it returns the script's rc), then release (it re-exits with that rc).
	trap '_immutable_relock_all; _arifos_release_lease' EXIT INT TERM HUP
else
	echo "⚠️  immutability_cycle.sh missing — deploy may fail on hardened nodes" >&2
fi

# ── Step 1: Build wheel ──────────────────────────────────────────────
echo "--- Step 1: Build immutable wheel ---"
cd "$REPO_DIR"
# 2026-09-16: stale build/lib + egg-info poison every wheel — scripts/
# shipped for months because a cached copy lived in build/lib even after
# pyproject include-list hygiene. Clean before every build.
rm -rf build arifos.egg-info
# 2026-10-21: use venv python explicitly — bare `python` on KVM8 may resolve
# to the Hermes toolchain python (/root/.hermes/tools/...) which lacks `build`.
# FI-002 2026-12-13 (triad audit): pyproject.toml carried a hand-written version
# ("1!2026.12.09+dfdf75cf5") while the code was built from another commit, so the wheel name,
# dist-info and release manifest named a commit that was not the one deployed. On a clean tree
# build from a `git archive` of HEAD with a version DERIVED from that commit (scripts/
# derive_build_version.py, PEP 440, epoch kept). A dirty tree (explicit override) keeps the old
# in-place build. Proof 2026-12-13: archive build of 44b4dc3 has the identical file set as the
# installed wheel (only console-script shims differ).
BUILD_SRC="$REPO_DIR"
if [ "$GIT_DIRTY" = "false" ]; then
	BUILD_SRC="$BUILD_DIR/src"
	mkdir -p "$BUILD_SRC"
	if ! git -C "$REPO_DIR" archive HEAD | tar -x -C "$BUILD_SRC"; then
		echo "ERROR: git archive HEAD failed"
		rm -rf "$BUILD_DIR"
		exit 1
	fi
	BUILD_VERSION="$("$VENV_PYTHON" "$REPO_DIR/scripts/derive_build_version.py" "$GIT_COMMIT")" || BUILD_VERSION=""
	if [ -z "$BUILD_VERSION" ] || ! "$VENV_PYTHON" "$REPO_DIR/scripts/derive_build_version.py" --apply "$BUILD_SRC" "$BUILD_VERSION" >/dev/null; then
		echo "ERROR: could not derive/apply build version for $GIT_COMMIT"
		rm -rf "$BUILD_DIR"
		exit 1
	fi
	echo "  build version: $BUILD_VERSION (derived from commit $GIT_COMMIT, built from clean archive)"
fi
(cd "$BUILD_SRC" && "$VENV_PYTHON" -m build --wheel --outdir "$BUILD_DIR") 2>&1 || {
	echo "ERROR: build failed"
	rm -rf "$BUILD_DIR"
	exit 1
}

WHEEL_FILE="$(ls "$BUILD_DIR"/*.whl 2>/dev/null | head -1)"
if [ -z "$WHEEL_FILE" ]; then
	echo "ERROR: no wheel produced"
	rm -rf "$BUILD_DIR"
	exit 1
fi
WHEEL_HASH="$(sha256sum "$WHEEL_FILE" | cut -d' ' -f1)"
WHEEL_NAME="$(basename "$WHEEL_FILE")"
echo "  Wheel:  $WHEEL_NAME"
echo "  SHA256: $WHEEL_HASH"
echo ""

# ── Step 2: Remove stale global install ──────────────────────────────
echo "--- Step 2: Remove stale global install ---"
# Remove from global site-packages (python3.13 dist-packages)
GLOBAL_SITE_PKG="$(python3 -c 'import site; print([p for p in site.getsitepackages() if "dist-packages" in p][0])' 2>/dev/null || echo "")"
if [ -n "$GLOBAL_SITE_PKG" ] && [ -d "$GLOBAL_SITE_PKG/arifosmcp" ]; then
	echo "  Removing: $GLOBAL_SITE_PKG/arifosmcp"
	rm -rf "$GLOBAL_SITE_PKG/arifosmcp"
	rm -f "$GLOBAL_SITE_PKG/arifos-"*.dist-info 2>/dev/null || true
	echo "  ✅ Global install removed"
else
	echo "  No global install found"
fi
echo ""

# ── Step 3: Install wheel into the active release venv ───────────────
echo "--- Step 3: Install wheel into $ACTIVE_VENV ---"
mkdir -p "$RELEASE_DIR"
cp "$WHEEL_FILE" "$RELEASE_DIR/"

# ONE_ORIGIN seed (first run only): build the active venv from the legacy
# venv's dependencies — WITHOUT the arifos lineage, stale dist-infos
# (1!2026.8.2 / 1!2026.9.2), or editable finder artifacts. Fresh venv has
# correct shebangs; deps arrive by copy so no network resolution.
if [ ! -x "$VENV_PYTHON" ]; then
	echo "  Seeding $ACTIVE_VENV from legacy /opt/arifos/venv ..."
	LEGACY_SP="$(ls -d /opt/arifos/venv/lib/python*/site-packages 2>/dev/null | head -1 || true)"
	python3 -m venv "$ACTIVE_VENV"
	if [ -n "$LEGACY_SP" ]; then
		NEW_SP="$ACTIVE_VENV/lib/$(basename "$(dirname "$LEGACY_SP")")/site-packages"
		rsync -a \
			--exclude 'arifosmcp/' \
			--exclude 'core/' \
			--exclude 'arifos/' \
			--exclude 'arifos-*.dist-info/' \
			--exclude '__editable__*' \
			--exclude '~*' \
			"$LEGACY_SP/" "$NEW_SP/"
	fi
	echo "  ✅ Active venv seeded"
fi

SITE_PKG_ROOT="$(cd / && "$VENV_PYTHON" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"

# Purge every arifos lineage artifact at site-packages ROOT (the old
# script computed the arifosmcp package dir — cleanup was a no-op).
"$VENV_PIP" uninstall -y arifos arifosmcp 2>/dev/null || true
rm -rf "$SITE_PKG_ROOT/arifosmcp" "$SITE_PKG_ROOT/core" "$SITE_PKG_ROOT/arifos"
rm -rf "$SITE_PKG_ROOT"/arifos-*.dist-info "$SITE_PKG_ROOT"/arifosmcp-*.dist-info
rm -f "$SITE_PKG_ROOT/arifos-core.pth" "$SITE_PKG_ROOT"/__editable__.arifos-*.pth \
	"$SITE_PKG_ROOT"/__editable___arifos_*.py

# Install fresh wheel — the ONLY arifos distribution in the active venv
"$VENV_PIP" install --no-deps "$WHEEL_FILE" 2>&1

# Axis C gate: exactly one arifos distribution, zero editable installs
# (|| true: empty glob is a PASS condition, not an ls error)
ARIFOS_DIST_COUNT=$({ ls -d "$SITE_PKG_ROOT"/arifos-*.dist-info 2>/dev/null || true; } | wc -l)
EDITABLE_COUNT=$({ ls "$SITE_PKG_ROOT"/__editable__.arifos-* 2>/dev/null || true; } | wc -l)
if [ "$ARIFOS_DIST_COUNT" -ne 1 ] || [ "$EDITABLE_COUNT" -ne 0 ]; then
	echo "❌ ONE-ORIGIN GATE: dist_count=$ARIFOS_DIST_COUNT editable=$EDITABLE_COUNT"
	rm -rf "$BUILD_DIR"
	exit 1
fi
echo "  ✅ Wheel installed (single distribution, zero editables)"

# ── S5 deploy-honesty: content-hash stamp (binary self-describes) ────
# 2026-09-23: the commit stamp alone cannot prove what the wheel contains
# (S5: no verifiable link between binary and commit). Hash the INSTALLED
# package's .py files and stamp the digest into arifosmcp/__init__.py so
# the deployed binary self-describes its actual content; the same digest
# is recorded in release-manifest.json. Verify recipe: strip the
# __content_sha256__ line from the installed __init__.py, re-run the
# pipeline below, compare. (The stamp line cannot contain its own digest
# — self-reference is cryptographically infeasible — hence the
# documented exclusion rule.)
PKG_DIR="$SITE_PKG_ROOT/arifosmcp"
if [ ! -d "$PKG_DIR" ]; then
	echo "❌ CONTENT-STAMP GATE: installed package missing: $PKG_DIR"
	rm -rf "$BUILD_DIR"
	exit 1
fi
CONTENT_SHA256="$(find "$PKG_DIR" -name '*.py' -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)"
if "$VENV_PYTHON" - "$PKG_DIR/__init__.py" "$CONTENT_SHA256" <<'STAMPEOF'; then
import re, sys
from pathlib import Path

init_py, digest = Path(sys.argv[1]), sys.argv[2]
text = init_py.read_text(encoding="utf-8")
line = f'__content_sha256__ = "{digest}"'
if re.search(r"^__content_sha256__\s*=.*$", text, flags=re.MULTILINE):
    text = re.sub(r"^__content_sha256__\s*=.*$", line, text, count=1, flags=re.MULTILINE)
else:
    if not text.endswith("\n"):
        text += "\n"
    text += line + "\n"
init_py.write_text(text, encoding="utf-8")
STAMPEOF
	echo "  ✅ Content stamp: __content_sha256__ = $CONTENT_SHA256"
else
	echo "❌ CONTENT-STAMP GATE: failed to stamp $PKG_DIR/__init__.py"
	rm -rf "$BUILD_DIR"
	exit 1
fi
echo ""

# Host identity config: /etc/arifos/identity.toml (root:root 0644)
install -d -m 0755 -o root -g root /etc/arifos
install -m 0644 -o root -g root "$REPO_DIR/identity.toml" /etc/arifos/identity.toml
echo "  ✅ identity.toml → /etc/arifos/identity.toml"

# ── Step 3.6: Venv self-containment gate ─────────────────────────────
# ONE_ORIGIN dep closure (2026-09-16): the venv must be self-contained —
# no kernel import may resolve from system dist-packages. The legacy venv
# silently leaned on /usr/local + /usr/lib for ~40 packages (incl. numpy,
# cryptography, asyncpg) since forever.
DEP_LEAN=$(cd / && env -i "$VENV_PYTHON" -c "
import sys, json
import arifosmcp.runtime.__main__
import arifosmcp.runtime.tools
import arifosmcp.runtime.rest_routes.rest_routes
lean = sorted({n.split('.')[0] for n, m in list(sys.modules.items())
    if (f := getattr(m, '__file__', None)) and 'dist-packages' in f
    and '$ACTIVE_VENV' not in f})
print(json.dumps(lean))
" 2>/dev/null || echo '["SCAN_FAILED"]')
if [ "$DEP_LEAN" != "[]" ]; then
	echo "❌ DEP-CLOSURE GATE: venv not self-contained: $DEP_LEAN"
	rm -rf "$BUILD_DIR"
	exit 1
fi
echo "  ✅ Venv self-contained (zero system-lean imports)"
echo ""

# Wheel content gate: exactly three legal roots, nothing else ships.
WHEEL_ROOTS=$(unzip -l "$RELEASE_DIR/$WHEEL_NAME" 2>/dev/null | awk '{print $4}' |
	grep -v '^$' | grep -v 'dist-info' | cut -d/ -f1 | sort -u | tr '\n' ' ')
case "$WHEEL_ROOTS" in
*"scripts"* | *"tests"* | *"archive"* | *"mcp_server"*)
	echo "❌ WHEEL GATE: illegal package root shipped: $WHEEL_ROOTS"
	rm -rf "$BUILD_DIR"
	exit 1
	;;
esac
echo "  ✅ Wheel roots: $WHEEL_ROOTS"

# ── Step 4: Verify import path (ONE_ORIGIN axis A) ───────────────────
echo "--- Step 4: Verify import origin ---"
IMPORT_PATH=$(cd / && "$VENV_PYTHON" -c "
import arifosmcp
from pathlib import Path
print(Path(arifosmcp.__file__).resolve())
" 2>/dev/null || echo "ERROR")

echo "  Import origin: $IMPORT_PATH"

# Axis A: origin must be inside the ACTIVE release venv — nothing else
# (no app tree, no global, no editable) may serve the kernel.
if echo "$IMPORT_PATH" | grep -q "^$ACTIVE_VENV"; then
	echo "  ✅ Runtime origin is the active release venv"
else
	echo "  ❌ ONE-ORIGIN GATE: import origin outside $ACTIVE_VENV"
	echo "     Origin: $IMPORT_PATH"
	rm -rf "$BUILD_DIR"
	exit 1
fi
echo ""

# ── Step 5-pre: Deploy canon package to /etc/arifos/canon ────────────
echo "--- Step 5-pre: Deploy canon package to /etc/arifos/canon ---"
# FHS formalization (2026-09-16): ratified authority lives at /etc — a
# DIFFERENT change cadence from code releases. Canon files are root-owned,
# 0644; the service reads but can never write them (drop-in 02-fhs-canon).
# Generated projections (tools_sot.yaml, capability_registry.json) are NOT
# canon — they stay code-shipped; hashes ride the release manifest only.
CANON_DIR_FHS="/etc/arifos/canon"
install -d -m 0755 -o root -g root "$CANON_DIR_FHS/charter"
install -m 0644 -o root -g root "$REPO_DIR/config/sovereignty.charter.json" \
	"$CANON_DIR_FHS/sovereignty.charter.json"
install -m 0644 -o root -g root "$REPO_DIR/config/charter/kernel.charter.yaml" \
	"$CANON_DIR_FHS/charter/kernel.charter.yaml"
install -m 0644 -o root -g root "$REPO_DIR/config/memory-admissibility-policy.yaml" \
	"$CANON_DIR_FHS/memory-admissibility-policy.yaml"
CANON_VERSION="$(date -u +%Y.%m.%d)-${GIT_COMMIT}"
CANON_MANIFEST_SHA=$(
	"$VENV_PYTHON" - "$CANON_DIR_FHS" "$CANON_VERSION" "$GIT_COMMIT" <<'PYEOF'
import hashlib, json, sys
from pathlib import Path

canon_dir, version, commit = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
names = [
    "sovereignty.charter.json",
    "charter/kernel.charter.yaml",
    "memory-admissibility-policy.yaml",
]
files = []
for name in names:
    p = canon_dir / name
    if p.is_file():
        files.append({"name": name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    else:
        sys.exit(f"canon file missing after install: {p}")
# Alpha-zen P7 (2026-09-22): the release train must reflect F13 ratifications
# from the AAA canon corpus — hash them into the manifest so /etc/arifos/canon
# staleness vs /root/AAA/canon is visible on every release.
external = []
aaa_canon_dir = Path("/root/AAA/canon")
if aaa_canon_dir.is_dir():
    import re as _re
    for fp in sorted(aaa_canon_dir.glob("*.md")):
        _m = _re.search(r"(\d{4}-\d{2}-\d{2})", fp.name)
        external.append({
            "name": fp.name,
            "sha256": hashlib.sha256(fp.read_bytes()).hexdigest(),
            "ratified_date": _m.group(1) if _m else None,
        })
manifest = {
    "canon_version": version,
    "ratified_by": "F13",
    "source_commit": commit,
    "files": files,
    "external_ratified_canon": external,
}
raw = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
(canon_dir / "canon-release.json").write_text(raw + "\n", encoding="utf-8")
print("sha256:" + hashlib.sha256(raw.encode()).hexdigest())
PYEOF
) || {
	echo "ERROR: canon package generation failed"
	rm -rf "$BUILD_DIR"
	exit 1
}
echo "  ✅ Canon deployed: $CANON_VERSION (manifest $CANON_MANIFEST_SHA)"
echo ""

# ── Step 5: Write release manifest ───────────────────────────────────
echo "--- Step 5: Write release manifest ---"
MANIFEST_FILE="$RELEASE_DIR/release-manifest.json"
cat >"$MANIFEST_FILE" <<MANIFEST_EOF
{
  "release": 1,
  "name": "Runtime Truth",
  "git_commit": "$GIT_COMMIT",
  "dirty": $GIT_DIRTY,
  "dirty_files": $GIT_DIRTY_JSON,
  "origin_main_commit": "$ORIGIN_COMMIT",
  "ahead_of_origin": $AHEAD_OF_ORIGIN,
  "on_origin_main": $DEPLOY_GATE_ON_MAIN,
  "unmerged_override": $DEPLOY_GATE_OVERRIDE,
  "unmerged_override_reason": $DEPLOY_GATE_OVERRIDE_REASON,
  "build_timestamp": "$BUILD_TS",
  "wheel_name": "$WHEEL_NAME",
  "wheel_sha256": "$WHEEL_HASH",
  "content_sha256": "$CONTENT_SHA256",
  "canon_version": "$CANON_VERSION",
  "canon_manifest_sha256": "$CANON_MANIFEST_SHA",
  "imported_from": "$IMPORT_PATH",
  "venv_python": "$VENV_PYTHON"
}
MANIFEST_EOF

# Deployment stamp: ONE stable path (build.py + reconciler read this).
# No legacy /opt/arifos/app stamp — that tree is retired by ONE_ORIGIN.
echo "$GIT_COMMIT" >"$STAMP_FILE"
# 2026-11-03 (F13 signed deploy chain): the wheel flow must ALSO advance the
# legacy app marker. ExecStartPost sync-deployed-commit reads /opt/arifos/app/
# .git_commit FIRST on every boot; with only the releases stamp updated, boot
# re-poisoned deployed-commit back to 948c56b ~4s after restart and Step 7
# failed for EVERY lane (rollback-* 29 Oct / 2 Nov / 3 Nov all explained).
# deploy_local_body.sh and deploy-to-runtime.sh already write BOTH markers;
# this restores flow parity. App marker must stay writable (sealing it traps
# all three flows). STRICT — a failed write must fail the deploy loudly.
printf "%s\n" "$GIT_COMMIT" >/opt/arifos/app/.git_commit

# Provision the exact scripts the observatory crontab executes. Versioning them
# only detects the defect; the cron paths must exist after every deploy.
CRON_SCRIPT_DIR="${CRON_SCRIPT_DIR:-/opt/arifos/app/scripts}"
mkdir -p "$CRON_SCRIPT_DIR"
for cron_script in emit_observatory_honest.py publish_federation_edges.py; do
  if [[ ! -f "$BUILD_SRC/scripts/$cron_script" ]]; then
    echo "missing cron payload in release archive: $BUILD_SRC/scripts/$cron_script" >&2
    exit 1
  fi
  install -m 0644 "$BUILD_SRC/scripts/$cron_script" "$CRON_SCRIPT_DIR/$cron_script"
done

# ── Deploy receipt (F2 2026-10-21, 333-AGI): the kernel's /health top-level
# deployed_commit reads /opt/arifos/current/receipts/latest.json. This script
# never wrote it, so the field served a stale SHA from an older pipeline while
# software_release showed the truth — two answers to one question (external
# audit P0 "status contract"). Write BOTH truths from ONE place, every deploy.
RECEIPT_DIR="/opt/arifos/current/receipts"
mkdir -p "$RECEIPT_DIR"
python3 - "$RECEIPT_DIR/latest.json" "$GIT_COMMIT" "$(git -C "$REPO_DIR" branch --show-current 2>/dev/null || echo main)" "$BUILD_TS" <<'PYRC'
import json, sys
path, commit, branch, ts = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
try:
    prev = json.load(open(path))
except Exception:
    prev = {}
json.dump({
    "commit_sha": commit,
    "branch": branch or "main",
    "build_time": ts,
    "deployed_via": "deploy-release.sh",
    "prev_commit_sha": prev.get("commit_sha"),
}, open(path, "w"), indent=1)
print(f"  Deploy receipt: {path} = {commit}")
PYRC
echo "$GIT_COMMIT" >"$REPO_DIR/.git_commit"

echo "  Manifest: $MANIFEST_FILE"
echo "  Deployment stamp: $STAMP_FILE = $GIT_COMMIT"
echo ""

# ── Step 6: Restart service ──────────────────────────────────────────
echo "--- Step 6: Restart arifOS service ---"
systemctl daemon-reload 2>/dev/null || true
systemctl restart "$SERVICE_NAME" 2>&1 || {
	echo "WARNING: restart failed, attempting manually"
	pkill -f "arifosmcp.runtime" 2>/dev/null || true
}

echo "  Waiting for service to become healthy..."
# 2026-10-07: success criterion was `status == healthy`, which is
# unsatisfiable whenever the constitutional layer is degraded — including
# when the drift this deploy is fixing is the cause. The script therefore
# reported failure on a perfectly good deploy. Criterion is now:
#   service answers /health at all, and status is not worse than the
#   pre-deploy baseline captured below.
PRE_STATUS_FILE="$(mktemp)"
if [ -n "${PRE_DEPLOY_STATUS:-}" ]; then
	echo "$PRE_DEPLOY_STATUS" >"$PRE_STATUS_FILE"
else
	curl -s -m 8 "http://localhost:8088/health?nocache=1" 2>/dev/null |
		python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('status',''))" 2>/dev/null \
			>"$PRE_STATUS_FILE" || true
fi
PRE_STATUS="$(cat "$PRE_STATUS_FILE" 2>/dev/null || echo "")"
rm -f "$PRE_STATUS_FILE"
echo "  pre-deploy status: ${PRE_STATUS:-<unknown>}"

# Rank: lower is worse. Unknown ranks worst so a dead kernel always fails.
_status_rank() {
	case "$1" in
	healthy) echo 2 ;;
	degraded) echo 1 ;;
	*) echo 0 ;;
	esac
}
PRE_RANK=$(_status_rank "$PRE_STATUS")

for i in $(seq 1 30); do
	STATUS=$(curl -s -m 8 "http://localhost:8088/health?nocache=1" 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('status',''))" 2>/dev/null || echo "")
	POST_RANK=$(_status_rank "$STATUS")
	if [ "$POST_RANK" -gt 0 ] && [ "$POST_RANK" -ge "$PRE_RANK" ]; then
		echo "  ✅ Kernel responding after ${i}s (status=${STATUS:-unknown}, baseline=${PRE_STATUS:-unknown})"
		break
	fi
	if [ "$i" -eq 30 ]; then
		echo "  ❌ Kernel did not reach an acceptable state (last=${STATUS:-<none>}, baseline=${PRE_STATUS:-unknown})"
		systemctl status "$SERVICE_NAME" --no-pager 2>&1 | tail -20
		rm -rf "$BUILD_DIR"
		exit 1
	fi
	sleep 2
done
echo ""

# ── Step 7: Verify runtime alignment ─────────────────────────────────
echo "--- Step 7: Verify runtime alignment ---"
ALIGNMENT=$(cd / && "$VENV_PYTHON" -c "
from arifosmcp.runtime.build import _git_sha_short
s = _git_sha_short()
print(f'running_commit={s}')
" 2>/dev/null || echo "running_commit=unknown")

RUNTIME_COMMIT=$(echo "$ALIGNMENT" | grep "running_commit" | cut -d= -f2)
echo "  Expected commit: $GIT_COMMIT"
echo "  Runtime commit:  $RUNTIME_COMMIT"

if [ "$RUNTIME_COMMIT" = "$GIT_COMMIT" ]; then
	echo "  ✅ Runtime aligned with source"
else
	# 2026-09-29 (audit item #16): this was warn-only, so a deploy could
	# complete with the running interpreter still importing a different
	# commit than the stamp claimed. Fail closed instead.
	echo "  ❌ 888_HOLD: runtime commit ($RUNTIME_COMMIT) != source commit ($GIT_COMMIT)"
	echo "     The stamp would name an artifact that is not the one imported."
	echo "     Rollback: $(cat /tmp/arifos_rollback_dir.txt 2>/dev/null || echo 'see /opt/arifos/releases/rollback-*')"
	if [ "${DEPLOY_ALLOW_RUNTIME_MISMATCH:-0}" = "1" ]; then
		echo "     DEPLOY_ALLOW_RUNTIME_MISMATCH=1 — continuing by explicit override (audited)"
	else
		exit 1
	fi
fi
echo ""

# ── Step 8: G1 release attestation (fail-soft) ───────────────────────
echo "--- Step 8: Release provenance attestation ---"
if "$VENV_PYTHON" "$REPO_DIR/scripts/emit_release_attestation.py" --emit 2>&1; then
	echo "  ✅ Attestation sealed to ledger"
else
	echo "  ⚠️  Attestation emission failed — deploy NOT rolled back (fail-soft); investigate /opt/arifos/releases/attestations/"
fi
echo ""

# ── Cleanup ──────────────────────────────────────────────────────────
# ── Step 8b: scheduled-job dependencies (fail-closed, FI-002 2026-12-13) ──
# The */30 observatory cron executed /opt/arifos/app/scripts/emit_observatory_honest.py, a file that was
# never in git main; a source sync removed it, every run since exited 2 and the public projection froze
# (fresh timestamp, stale content). A release that restarts the kernel must prove cron's files exist.
echo "--- Step 8b: Scheduled-job dependencies ---"
CRON_DEPS_RC=0
CRON_DEPS_OUT="$("$VENV_PYTHON" "$REPO_DIR/scripts/verify_cron_dependencies.py" 2>&1)" || CRON_DEPS_RC=$?
printf '%s\n' "$CRON_DEPS_OUT" | grep -E 'MISSING|UNKNOWN|cron dependencies' | sed 's/^/  /' || true
if [ "$CRON_DEPS_RC" -eq 0 ]; then
	echo "  ✅ every file executed by cron exists"
else
	echo "  ❌ cron references missing/unreadable files (rc=$CRON_DEPS_RC) — gate below will fail this deploy"
fi
echo ""

rm -rf "$BUILD_DIR"
echo "═══ Release 1 deploy complete ═══"
echo "  Commit: $GIT_COMMIT"
echo "  Wheel:  $WHEEL_NAME"
echo "  Hash:   $WHEEL_HASH"
echo "  DITEMPA BUKAN DIBERI"

# ── Step 9: INDEPENDENT PROOF EXECUTOR (fail-closed) ─────────────────
# 2026-09-29 (333-AGI, referential-integrity audit item #17).
# verify_attestation.py existed, scored PASS/WARN/FAIL, and was called by
# NOTHING — no Makefile target, no CI workflow, no deploy step. A verifier
# with no caller is a name that creates the prior "attestation is verified"
# while verifying nothing. Wiring it here makes the invariant continuous:
#   declared = built = deployed = observed, from a clean tree, or the
#   deploy reports failure instead of silently succeeding.
echo ""
echo "--- Step 9: Independent attestation proof (fail-closed) ---"
if "$VENV_PYTHON" "$REPO_DIR/scripts/verify_attestation.py" --strict 2>&1; then
	echo "  ✅ Attestation verified: PASS (declared == built == deployed == observed)"
else
	VERIFY_RC=$?
	echo "  ❌ Attestation gate FAILED (rc=$VERIFY_RC). The artifact above IS live and healthy;"
	echo "     the provenance invariant is not satisfied. Do not treat this deploy as sealed."
	echo "     Investigate: /opt/arifos/releases/release-manifest.json + :8088/health software_release"
	# DP-F (2026-11-17, 333-AGI): release the lease HERE, not only via the EXIT
	# trap. Step 0.5 sources immutability_cycle.sh, whose relock trap REPLACES
	# _arifos_release_lease as the EXIT handler — so every failure path after
	# step 0.5 leaked its lease for the full TTL (measured: dl-18254bcc99ca,
	# acquired 05:37:54Z, no RELEASED event, blocked the next deploy 30 min).
	if [ -z "${_ARIFOS_LEASE_RELEASED:-}" ]; then
		"$_ARIFOS_PY" "$_ARIFOS_LEASE" release --actor "$_LEASE_ACTOR" \
			--session "$_LEASE_SESSION" --receipt "step9-attestation-fail" >/dev/null 2>&1 ||
			echo "  ⚠️  lease release failed on the attestation-fail path (see deploy_lease.py status)"
		_ARIFOS_LEASE_RELEASED=1
	fi
	exit 1
fi

# Step 9b: scheduled-job dependency gate (FI-002 2026-12-13). Runs after the attestation proof so a
# missing cron script is reported even when provenance is clean.
if [ "${CRON_DEPS_RC:-0}" -ne 0 ]; then
	echo "  ❌ Scheduled-job dependency gate FAILED (rc=$CRON_DEPS_RC): the kernel is live, but cron would execute files that do not exist."
	echo "     Do not treat this deploy as closed. Fix the cron path or provision the file from git, then rerun."
	if [ -z "${_ARIFOS_LEASE_RELEASED:-}" ]; then
		"$_ARIFOS_PY" "$_ARIFOS_LEASE" release --actor "$_LEASE_ACTOR" \
			--session "$_LEASE_SESSION" --receipt "step9b-cron-deps-fail" >/dev/null 2>&1 ||
			echo "  ⚠️  lease release failed on the cron-deps-fail path (see deploy_lease.py status)"
		_ARIFOS_LEASE_RELEASED=1
	fi
	exit 1
fi

# ═══════════════════════════════════════════════════════════════════════════════
# CANON GATE: tools/list == capability_registry.json (surface consistency)
# Fail the build if tools don't match — don't let a 9th tool ship again.
# ═══════════════════════════════════════════════════════════════════════════════
echo "--- Step 5.5: Canon gate (surface consistency) ---"
CANON_RESULT=$("$VENV_PYTHON" -c "
import json, sys
from arifosmcp.abi.kernel_abi import tool_names_for_profile, profile_contract

profile = 'public_agent'
abi_tools = set(tool_names_for_profile(profile))
print(f'ABI profile tools ({len(abi_tools)}): {sorted(abi_tools)}')

# Also check capability_registry
with open('$REPO_DIR/arifosmcp/abi/capability_registry.json') as f:
    cr = json.load(f)
cr_ids = set(c['capability_id'] for c in cr['capabilities'])
print(f'Capability registry ({len(cr_ids)}): {sorted(cr_ids)}')

# Check policy_registry for public_agent
with open('$REPO_DIR/arifosmcp/abi/policy_registry.json') as f:
    pr = json.load(f)
pa_caps = set(pr['profiles']['public_agent']['capabilities'])
print(f'Policy public_agent ({len(pa_caps)}): {sorted(pa_caps)}')

# All three must be consistent.
# Fixed 2026-09-15 (333-AGI): the gate compared raw ABI TOOL names against
# policy CAPABILITY ids — different namespaces, so it could never pass.
# Correct invariant: policy caps, mapped through capability_registry to
# provider tool names, must equal the ABI profile's tool names, and every
# policy cap must exist in the capability registry.
by_id = {c['capability_id']: c for c in cr['capabilities']}
unknown_caps = pa_caps - set(by_id)
pa_tools = set(by_id[c]['provider']['tool'] for c in pa_caps if c in by_id)

if unknown_caps:
    print(f'MISMATCH: policy caps missing from capability registry: {sorted(unknown_caps)}')
    sys.exit(1)
if abi_tools != pa_tools:
    print(f'MISMATCH: ABI tools != policy caps mapped to tools')
    print(f'  ABI - Policy(tools): {abi_tools - pa_tools}')
    print(f'  Policy(tools) - ABI: {pa_tools - abi_tools}')
    sys.exit(1)

print('✅ Canon gate: ABI, capability, and policy registries consistent')
" 2>&1) || {
	echo "ERROR: Canon gate failed — surface inconsistency detected"
	echo "$CANON_RESULT"
	echo "Aborting deploy. Fix the ABI registries before deploying."
	rm -rf "$BUILD_DIR"
	exit 1
}
echo "$CANON_RESULT"
echo ""

# ── DP-E: explicit lease release on green exit (2026-11-11) ──────────
# Every green deploy leaked its lease (4x LEASE_EXPIRED_UNRELEASED in the
# epoch ledger; the EXIT trap alone never produced a RELEASED row). The
# trap stays as the failure-path fallback; _ARIFOS_LEASE_RELEASED keeps
# the second call silent on green runs.
if "$_ARIFOS_PY" "$_ARIFOS_LEASE" release --actor "$_LEASE_ACTOR" \
	--session "$_LEASE_SESSION" --receipt "${0##*/}" \
	--exit-code 0 --observed-head "$(git -C /root/arifOS rev-parse HEAD 2>/dev/null || echo unknown)" \
	>/dev/null 2>&1; then
	_ARIFOS_LEASE_RELEASED=1
	echo "✓ deploy lease released (green path)"
else
	echo "WARNING: explicit lease release failed — trap fallback armed; check deploy_lease.py status" >&2
fi
