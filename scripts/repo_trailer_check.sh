#!/usr/bin/env bash
# repo_trailer_check.sh — validate EVERY REPO= trailer in a commit body.
#
# Contract: a commit may carry one or more `REPO=` trailers. The commit routes
# correctly when EVERY trailer names the target repo (case-insensitive, and
# accepting an `org/repo` form). Any trailer naming a different repo is a
# routing error.
#
# Replaces the inline check in .github/workflows/repo-routing-validation.yml,
# which concatenated every trailer value into one string:
#
#   DECLARED=$(echo "$body" | grep -i "^REPO=" | sed 's/^REPO=//i' \
#              | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
#
# `tr -d '[:space:]'` strips the NEWLINES between trailer lines too, so a commit
# carrying `REPO=arifOS` and `REPO=arifos` collapsed to the single value
# "arifosarifos" and failed against target "arifos" — a false positive that
# blocked PR #1159 (run 50999789842) on two commits that declared the correct
# repo twice in different case.
#
# Usage:  repo_trailer_check.sh <target-repo> < commit-body
# Exit :  0 = every trailer matches target
#         1 = at least one trailer names a different repo
#         2 = no REPO= trailer present (caller decides warn vs fail)
#         3 = bad usage
set -euo pipefail

TARGET="${1:-}"
if [ -z "$TARGET" ]; then
  echo "usage: $0 <target-repo>   (commit body on stdin)" >&2
  exit 3
fi

TARGET_LC="$(printf '%s' "$TARGET" | tr '[:upper:]' '[:lower:]')"

FOUND=0
declare -a BAD=()

while IFS= read -r line; do
  # Anchored at line start, case-insensitive — matches `REPO=`, `repo=`, `Repo=`.
  case "$line" in
    [Rr][Ee][Pp][Oo]=*) ;;
    *) continue ;;
  esac

  FOUND=1
  val="${line#*=}"
  val="$(printf '%s' "$val" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
  val="${val##*/}"  # accept org/repo or bare repo

  if [ "$val" != "$TARGET_LC" ]; then
    BAD+=("$val")
  fi
done

if [ "$FOUND" -eq 0 ]; then
  exit 2
fi

if [ "${#BAD[@]}" -gt 0 ]; then
  printf 'REPO mismatch: %s (expected %s)\n' "${BAD[*]}" "$TARGET"
  exit 1
fi

exit 0
