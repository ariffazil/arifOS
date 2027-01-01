#!/usr/bin/env bash
# deploy_main_gate.sh — refuse to deploy any commit that is not on origin/main.
# DITEMPA BUKAN DIBERI
#
# 2026-12-30: production ran 77ce8f1, a commit that existed only on an unmerged
# PR branch (#1175). deploy-release.sh computed ahead_of_origin, then built
# anyway ("Recorded, not blocked"). A hand deploy therefore bypassed merge,
# review, CI and witness — every gate the doctrine names. This gate closes that.
#
# Rule: HEAD must be origin/main or an ancestor of it (rollback to an older main
# commit stays legal; the lineage gate in deploy-release.sh guards regressions).
# origin/main is FETCHED first; a stale local ref is not evidence.
#
# Usage:   scripts/deploy_main_gate.sh <repo_dir>
# Exit:    0 = on main (or audited override), 1 = HOLD.
# Stdout:  machine-readable lines for the caller's manifest:
#            DEPLOY_GATE_ON_MAIN=true|false
#            DEPLOY_GATE_ORIGIN_MAIN=<40-char sha>
#            DEPLOY_GATE_OVERRIDE=true|false
#            DEPLOY_GATE_OVERRIDE_REASON=<text>
# Override (audited, F13 only): DEPLOY_ALLOW_UNMERGED=1 DEPLOY_UNMERGED_REASON="..."
#   Both are required; the override is printed to stderr and returned to the
#   caller so it lands in the release manifest. A reason-less override is refused.
set -uo pipefail

REPO="${1:-}"
if [ -z "$REPO" ] || ! git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
	echo "❌ 888_HOLD: deploy_main_gate: '$REPO' is not a git repository" >&2
	exit 1
fi

emit() {
	printf 'DEPLOY_GATE_ON_MAIN=%s\n' "$1"
	printf 'DEPLOY_GATE_ORIGIN_MAIN=%s\n' "$2"
	printf 'DEPLOY_GATE_OVERRIDE=%s\n' "$3"
	printf 'DEPLOY_GATE_OVERRIDE_REASON=%s\n' "$4"
}

override_or_hold() {
	# $1 = why, $2 = origin sha (may be empty)
	if [ "${DEPLOY_ALLOW_UNMERGED:-0}" = "1" ]; then
		if [ -z "${DEPLOY_UNMERGED_REASON:-}" ]; then
			echo "❌ 888_HOLD: DEPLOY_ALLOW_UNMERGED=1 without DEPLOY_UNMERGED_REASON — refused." >&2
			exit 1
		fi
		echo "⚠️  DEPLOY_ALLOW_UNMERGED=1 — $1 — deploying by explicit F13 override." >&2
		echo "   reason: $DEPLOY_UNMERGED_REASON (recorded in release manifest)" >&2
		emit false "$2" true "$DEPLOY_UNMERGED_REASON"
		exit 0
	fi
	echo "❌ 888_HOLD: $1" >&2
	echo "   Production may only run commits that are on origin/main." >&2
	echo "   Fix: merge the PR, then deploy main. Override (audited, F13 only):" >&2
	echo "     DEPLOY_ALLOW_UNMERGED=1 DEPLOY_UNMERGED_REASON=\"...\" <deploy command>" >&2
	exit 1
}

if ! git -C "$REPO" fetch --quiet origin main 2>/dev/null; then
	# Immutable-tree fallback (2027-01-02): on a chattr +i tree plain git cannot
	# write .git/FETCH_HEAD, so this gate refused EVERY deploy from /root/arifOS
	# while arifos-deploy-reconciler looped "drift detected — deploying" → exit 1
	# → "Deactivated successfully" (11 silent refusals in 3h, 2027-01-02). git-lane
	# is the sanctioned .git writer (same remote, same refspec) — not an override:
	# on-main is still verified against a freshly fetched origin/main.
	if command -v git-lane >/dev/null 2>&1 && git-lane "${DEPLOY_GATE_LANE:-hermes}" -C "$REPO" fetch --quiet origin main 2>/dev/null; then
		echo "ℹ deploy gate: fetched origin/main via git-lane (immutable .git tree)" >&2
	else
		override_or_hold "cannot fetch origin/main — on-main status unverifiable (fail closed)" ""
	fi
fi

HEAD_SHA="$(git -C "$REPO" rev-parse HEAD)"
ORIGIN_SHA="$(git -C "$REPO" rev-parse origin/main)"

if git -C "$REPO" merge-base --is-ancestor "$HEAD_SHA" "$ORIGIN_SHA"; then
	echo "✓ deploy gate: HEAD ${HEAD_SHA:0:7} is on origin/main (${ORIGIN_SHA:0:7})" >&2
	emit true "$ORIGIN_SHA" false ""
	exit 0
fi

AHEAD="$(git -C "$REPO" rev-list --count "$ORIGIN_SHA..$HEAD_SHA")"
override_or_hold "HEAD ${HEAD_SHA:0:7} is NOT on origin/main (${ORIGIN_SHA:0:7}); $AHEAD commit(s) exist only off main" "$ORIGIN_SHA"
