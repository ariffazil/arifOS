#!/usr/bin/env bash
# Rule-B proof for scripts/repo_trailer_check.sh.
#
# RED before the fix: the inline validator in repo-routing-validation.yml
# concatenated duplicate trailers into "arifosarifos" and rejected commits that
# declared the correct repo twice. This suite asserts the behaviour the routing
# contract actually requires.
#
# Run:  bash tests/ci/test_repo_trailer_check.sh
set -uo pipefail

SCRIPT="$(cd "$(dirname "$0")/../.." && pwd)/scripts/repo_trailer_check.sh"
PASS=0
FAIL=0

check() {
  local name="$1" body="$2" target="$3" want="$4"
  local got
  printf '%s' "$body" | "$SCRIPT" "$target" >/dev/null 2>&1
  got=$?
  if [ "$got" = "$want" ]; then
    printf '  ok   %-52s (exit %s)\n' "$name" "$got"
    PASS=$((PASS + 1))
  else
    printf '  FAIL %-52s (exit %s, want %s)\n' "$name" "$got" "$want"
    FAIL=$((FAIL + 1))
  fi
}

echo "repo_trailer_check.sh — routing contract"

# --- the regression that blocked PR #1159 ---
check "duplicate trailers, same repo, mixed case" \
  $'fix: thing\n\nREPO=arifOS\n\nREPO=arifos\n' "arifOS" 0
check "duplicate trailers, identical case" \
  $'fix: thing\n\nREPO=arifOS\nREPO=arifOS\n' "arifOS" 0
check "three trailers, all same repo" \
  $'fix: thing\n\nREPO=arifOS\nREPO=arifos\nREPO=ARIFOS\n' "arifOS" 0

# --- single trailer, unchanged behaviour ---
check "single trailer lowercase"      $'fix: x\n\nREPO=arifos\n'        "arifOS" 0
check "single trailer mixed case"    $'fix: x\n\nREPO=arifOS\n'        "arifOS" 0
check "org/repo form"                $'fix: x\n\nREPO=ariffazil/arifOS\n' "arifOS" 0
check "wrong repo"                   $'fix: x\n\nREPO=AAA\n'           "arifOS" 1
check "wrong repo, org form"         $'fix: x\n\nREPO=ariffazil/AAA\n'  "arifOS" 1

# --- must stay strict: one good trailer cannot mask one bad ---
check "mixed good + bad trailers" \
  $'fix: x\n\nREPO=arifOS\nREPO=AAA\n' "arifOS" 1
check "bad trailer listed first" \
  $'fix: x\n\nREPO=AAA\nREPO=arifOS\n' "arifOS" 1

# --- no trailer is the caller's call (warn-only upstream) ---
check "no trailer"                   $'fix: x\n\nno trailers here\n'   "arifOS" 2
check "REPO only in body prose"      $'fix: x\n\nthe REPO= field is documented\n' "arifOS" 2

# --- anchoring: indented / suffixed lines must not count as trailers ---
check "indented REPO is not a trailer" \
  $'fix: x\n\n    REPO=AAA\n' "arifOS" 2
check "trailer-like word not at line start" \
  $'fix: x\n\nsee XREPO=AAA\n' "arifOS" 2

echo
echo "passed: $PASS   failed: $FAIL"
[ "$FAIL" -eq 0 ] || exit 1
echo "ALL GREEN"
