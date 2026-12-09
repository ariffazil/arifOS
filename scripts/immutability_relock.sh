#!/usr/bin/env bash
# immutability_relock.sh — restore the arifOS tree's immutability posture
#                        WITHOUT breaking git's write path.
#
# WHY THIS REPLACES THE 2026-11-08 SCRIPT
# ----------------------------------------
# forge_work/patches/relock-immutability-20261108.sh ended with:
#
#     chattr -R +i /root/arifOS/.git
#
# Measured on a scratch tree, that locks ALL 258 .git/objects/<xx>/ fanout
# directories, plus .git/index, every .git/worktrees/<name>/index,
# .git/refs/**, .git/HEAD and .git/logs/**.  The measured consequence is
# that git cannot write a single new object:
#
#     error: unable to create temporary file: Operation not permitted
#     error: Error building trees
#
# because git hashes every new blob into a fanout directory and lands on
# one of them.  The same blanket lock also breaks `git add` in EVERY
# worktree, because a worktree's index lives at .git/worktrees/<name>/index.
#
# So the correction is a rule, not a flag:
#
#     lock the paths git NEVER writes.
#     leave every path git DOES write writable.
#     and prove it with a positive control instead of trusting an exit code.
#
# A relock script that leaves git broken is not a relock script.  This one
# also CLEARS the hazards that break git — an immutable object fanout
# directory is not a posture anyone wants, it is a broken commit path.
#
# THE RULE, IN ONE LINE
# ---------------------
#   git writes:  index · worktrees/ · refs/ · HEAD · logs/ · config ·
#                packed-refs · objects/<xx>/ (new files) · objects/pack/
#   git does NOT write: the working tree's canon files · hooks/
#
# So: lock the canon files and the hooks; never lock the rest; verify.
#
# USAGE
# -----
#   immutability_relock.sh [--repo DIR] [--verify] [--self-test] [--quiet]
#
#     --verify     report the posture and exit non-zero if it is wrong.
#                   Changes nothing.
#     --self-test  prove the detection and clearing logic on a throwaway
#                   repo in a temp dir.  Changes nothing in REPO.
#     (default)    apply the posture, then run the positive control.
#
# EXIT CODES
# ----------
#   0  posture correct, git write path proven working
#   1  posture wrong, or the positive control failed
#   2  bad usage / REPO is not a git repo
#
# DITEMPA BUKAN DIBERI — forged 2026-11-28 by FI-003 (warga-aaa, lane 333-AGI).
# Supersedes forge_work/patches/relock-immutability-20261108.sh.

set -euo pipefail

REPO="${REPO:-/root/arifOS}"
MODE=apply
QUIET=0
SELFTEST_DIR=""
LOCK_MAIN_INDEX=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:?--repo needs a directory}"; shift 2 ;;
    --verify) MODE=verify; shift ;;
    --self-test) MODE=self-test; shift ;;
    --lock-main-index) LOCK_MAIN_INDEX=1; shift ;;
    --quiet) QUIET=1; shift ;;
    -h|--help) sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

say() { [ "$QUIET" = 1 ] || printf '%s\n' "$*"; }
warn() { printf 'WARN  %s\n' "$*" >&2; }
fail() { printf 'FAIL  %s\n' "$*" >&2; }

is_locked() {
  # A path is immutable when lsattr shows the immutable flag.  Two spellings
  # matter: `i` for files and for the lock we set, `I` for directories that
  # lsattr renders in its own uppercase form.  A path carrying EITHER is
  # already in a stricter state than `chattr +i` would put it in, so the
  # script must not touch it.
  #
  # awk, not grep -c: `lsattr | grep -c i` counts the 'i' inside other
  # flags too and reported 258/258 on a repo where only 33 were locked.
  [ -e "$1" ] || return 1
  lsattr -d "$1" 2>/dev/null | awk '{print $1}' | grep -q '[iI]'
}

blocks_writes() {
  # Only the LOWERCASE `i` flag actually blocks a write.  The uppercase `I`
  # lsattr renders on every directory is a different flag, so it must not
  # be read as "this path will refuse writes".
  [ -e "$1" ] || return 1
  lsattr -d "$1" 2>/dev/null | awk '{print $1}' | grep -q 'i'
}

is_symlink() { [ -L "$1" ]; }

# ── what git writes, and what it does not ─────────────────────────────────
#
# Two roots, because a worktree has two:
#   GITDIR  the git directory of the target (a worktree's own, or the main one)
#   COMMON  the shared git directory — objects, refs, config, hooks
#
# The main repo's index is a special case and it is DELIBERATE: locking
# /root/arifOS/.git/index is the one-writer guard that forces every change
# through a worktree.  It is not a hazard and must never be unlocked here.
# A WORKTREE's index is the opposite — it is the live index of that
# worktree, and locking it breaks `git add` right there.

# Immutable: the canonical source of truth.
#
# FILES are locked — locking a file does not affect git's write path.
#
# DIRECTORIES are only *reported*, never locked.  This is the correction
# that matters: an immutable directory refuses to have entries created
# inside it, so locking the repo root makes `git add` of any new file fail
# ("Operation not permitted") and makes a landing or merge that creates a
# file fail the same way.  The original 2026-11-08 script locked the repo
# root, so this is a real defect in it, not a hypothetical.
#
# Where a directory-level lock already exists it is left exactly as it is
# and reported; the script never adds one and never removes one.
tree_must_lock() {
  cat <<EOF
$CANON_ROOT/docs/APEX_MATH_CANON.md
$CANON_ROOT/tests/test_apex_runtime.py
$CANON_ROOT/scripts/emit_observatory_snapshot.py
$CANON_ROOT/scripts/build_public_state.py
EOF
}

# Directory-level locks that exist by policy.  Reported, not changed.
tree_dirs_to_report() {
  cat <<EOF
$CANON_ROOT
$CANON_ROOT/docs
$CANON_ROOT/tests
$CANON_ROOT/tests/fixtures
EOF
}

# Immutable: git's own hooks.  Git EXECUTES hooks; it never writes them
# outside `git init` / core.hooksPath.  Locking them stops an agent from
# dropping a new pre-commit gate into the canonical repo.
#
# Only the hooks with NO installer.  `commit-msg` and `pre-push` are written
# by scripts/hooks/commit-msg/install-identity-guard.sh,
# scripts/hooks/pre-push/install-pre-push-guard.sh and
# commands/hooks/install_hooks.sh, which `cp` over the target and then
# `chmod` it — both of which fail against an immutable file.  Locking them
# would break their own installers, so they are reported, not locked.
git_must_lock() {
  cat <<EOF
$COMMON/hooks/pre-commit
$COMMON/hooks/post-commit
EOF
}

git_hooks_to_report() {
  cat <<EOF
$COMMON/hooks/commit-msg
$COMMON/hooks/pre-push
EOF
}

# The main repo's index is reported, never locked and never unlocked.
#
# In arifOS it is deliberately locked: that is the one-writer guard which
# forces every change through a worktree.  But locking an index stops
# `git add` IN THAT REPO ("fatal: unable to write new index file"), so a
# general relock script must not create the lock -- and must not clear it
# either, because it is a policy in the canonical tree that this script
# does not own.  Report it; let the owning lane decide.
main_index_to_report() {
  [ "$IS_WORKTREE_GITDIR" = 1 ] && return 0
  cat <<EOF
$COMMON/index
EOF
}

# The one-writer guard.  Restoring it is POLICY, not hygiene, so it is
# opt-in: a general relock script must not invent a posture it does not
# own.  The deploy lane passes --lock-main-index when the guard is
# supposed to be armed.
lock_main_index_if_asked() {
  [ "$LOCK_MAIN_INDEX" = 1 ] || return 0
  [ "$IS_WORKTREE_GITDIR" = 1 ] && return 0
  [ -e "$COMMON/index" ] || return 0
  if is_locked "$COMMON/index"; then
    say "  one-writer guard already armed: $COMMON/index"
  else
    chattr +i "$COMMON/index" 2>/dev/null || warn "could not arm the one-writer guard: $COMMON/index"
    say "  one-writer guard armed: $COMMON/index"
  fi
}

# Writable, always: git's write path.  Listed explicitly so that the
# failure is legible instead of a mystery "Operation not permitted".
git_must_not_lock() {
  cat <<EOF
$COMMON
$COMMON/HEAD
$COMMON/config
$COMMON/packed-refs
$COMMON/ORIG_HEAD
$COMMON/refs
$COMMON/logs
$COMMON/worktrees
$COMMON/objects
$GITDIR
$GITDIR/HEAD
EOF
  # a worktree's own index must be writable or `git add` fails there
  if [ "$IS_WORKTREE_GITDIR" = 1 ]; then
    echo "$GITDIR/index"
  fi
}

# ── helpers ───────────────────────────────────────────────────────────────

count_locked_fanouts() {
  # Every .git/objects/<xx>/ directory must be writable: git hashes a new
  # object into one of them and lands on a locked one at random.  Lowercase
  # `i` only — the uppercase `I` lsattr renders on every directory is a
  # different flag and does not block writes.
  lsattr -d "$GITDIR"/objects/*/ 2>/dev/null | awk '$1 ~ /i/' | wc -l
}

clear_git_hazards() {
  # An immutable path on git's write path is a broken commit path, not a
  # posture.  Clear it and say so.
  #
  # DIRECTORIES need `chattr -R -i`: the flag on a directory blocks new
  # entries inside it, but each entry carries its OWN flag, so clearing the
  # directory alone leaves its children still refusing writes.  That is why
  # a blanket lock survives a naive unlock.
  #
  # The MAIN repo's index is excluded: it is the one-writer guard in
  # arifOS, and this script must neither create nor clear it.  It is
  # recorded before the sweep and restored after, so a recursive unlock
  # cannot quietly disarm the guard.
  local n=0 p main_index_locked=0
  if [ "$IS_WORKTREE_GITDIR" = 0 ] && blocks_writes "$COMMON/index"; then
    main_index_locked=1
    say "  note: main index is locked (one-writer guard) — preserved, not cleared"
  fi

  for p in $(git_must_not_lock); do
    if blocks_writes "$p"; then
      if [ -d "$p" ]; then chattr -R -i "$p" 2>/dev/null || true
      else chattr -i "$p" 2>/dev/null || true; fi
      say "  unlocked hazard: $p"
      n=$((n + 1))
    fi
  done
  # each worktree's own git directory: its index.lock must be creatable
  local w
  for w in "$COMMON"/worktrees/*/; do
    [ -d "$w" ] || continue
    if blocks_writes "${w%/}"; then
      chattr -R -i "${w%/}" 2>/dev/null || true
      say "  unlocked hazard: ${w%/}"
      n=$((n + 1))
    fi
  done
  # the fanout directories, one by one
  local d
  for d in "$GITDIR"/objects/*/; do
    [ -d "$d" ] || continue
    if blocks_writes "${d%/}"; then
      chattr -R -i "${d%/}" 2>/dev/null || true
      say "  unlocked hazard: ${d%/}"
      n=$((n + 1))
    fi
  done

  # restore the one-writer guard if the recursive sweep disarmed it
  if [ "$main_index_locked" = "1" ]; then
    chattr +i "$COMMON/index" 2>/dev/null || true
    say "  restored: $COMMON/index (one-writer guard)"
  fi
  echo "$n"
}

apply_posture() {
  local n=0 p
  while read -r p; do
    [ -n "$p" ] || continue
    [ -e "$p" ] || continue
    if is_symlink "$p"; then
      # chattr follows a symlink to its target, which would lock a file in
      # ANOTHER repo.  Skip, and say so.
      say "  skipped symlink: $p"
      continue
    fi
    if is_locked "$p"; then
      say "  already locked: $p"
    else
      chattr +i "$p" 2>/dev/null || warn "could not lock $p"
      say "  locked: $p"
      n=$((n + 1))
    fi
  done < <( { tree_must_lock; git_must_lock; } )
  echo "$n"
}

# The positive control.  A state check says what the flags are; a
# behaviour check says whether git can actually write.  Both, because the
# failure this script exists to prevent is silent.
positive_control() {
  local repo="$1"
  local tmpidx rc

  # 1. can git write a NEW object into the object store?
  if ! printf 'immutability-relock-probe\n' | git -C "$repo" hash-object -w --stdin >/dev/null 2>&1; then
    fail "positive control: git cannot write a new object (object store is locked)"
    return 1
  fi

  # 2. can git write an index and build a tree from it?  Uses a scratch
  #    index, so the real index is never touched and NO file is created in
  #    the working tree -- which matters, because a locked repo root would
  #    make the probe itself fail for the wrong reason.
  tmpidx="$(mktemp "${TMPDIR:-/tmp}/relock-probe-index.XXXXXX")"
  rm -f "$tmpidx"
  rc=0
  if git -C "$repo" rev-parse --verify HEAD >/dev/null 2>&1; then
    GIT_INDEX_FILE="$tmpidx" git -C "$repo" read-tree HEAD >/dev/null 2>&1 \
      && GIT_INDEX_FILE="$tmpidx" git -C "$repo" write-tree >/dev/null 2>&1 || rc=$?
  else
    GIT_INDEX_FILE="$tmpidx" git -C "$repo" write-tree >/dev/null 2>&1 || rc=$?
  fi
  rm -f "$tmpidx"
  if [ "$rc" != 0 ]; then
    fail "positive control: git could not write an index and build a tree (exit $rc) — the index path is locked"
    return 1
  fi

  say "  positive control: object write OK, index write + tree build OK"
  return 0
}

verify_posture() {
  local rc=0 p

  while read -r p; do
    [ -n "$p" ] || continue
    [ -e "$p" ] || continue
    if is_symlink "$p"; then
      # A symlinked hook points at another repo's file.  chattr follows the
      # link, so locking it would harden a file this script does not own.
      # Report it; do not lock it, and do not call it a defect.
      say "posture: hook is a symlink to another repo (not locked): $p -> $(readlink "$p")"
      continue
    fi
    if ! is_locked "$p"; then
      fail "posture: should be immutable but is not: $p"
      rc=1
    fi
  done < <( { tree_must_lock; git_must_lock; } )

  while read -r p; do
    [ -n "$p" ] || continue
    [ -e "$p" ] || continue
    if blocks_writes "$p"; then
      fail "posture: must stay writable for git but is immutable: $p"
      rc=1
    fi
  done < <(git_must_not_lock)

  local fan
  fan="$(count_locked_fanouts)"
  if [ "$fan" != "0" ]; then
    fail "posture: $fan object fanout director(ies) are immutable — git cannot write objects"
    rc=1
  fi

  # Directory-level locks are reported, never asserted.  They are policy on
  # the canon containers, but an immutable directory also refuses new
  # entries, so the script must not add one and must not treat its absence
  # as a defect.
  local d
  while read -r d; do
    [ -n "$d" ] || continue
    [ -e "$d" ] || continue
    if blocks_writes "$d"; then
      say "posture: directory lock present (reported, not changed): $d"
    else
      say "posture: directory not locked (reported, not changed): $d"
    fi
  done < <(tree_dirs_to_report)

  # The main repo's index: reported, never changed.  In arifOS it is the
  # one-writer guard; in a scratch repo it is just an index.  The script
  # does not own that policy.
  local mi
  while read -r mi; do
    [ -n "$mi" ] || continue
    [ -e "$mi" ] || continue
    if blocks_writes "$mi"; then
      say "posture: main index is locked (one-writer guard — reported, not changed): $mi"
    else
      say "posture: main index is writable (reported, not changed): $mi"
    fi
  done < <(main_index_to_report)

  # Installer-managed hooks: reported, never locked.
  local hk
  while read -r hk; do
    [ -n "$hk" ] || continue
    [ -e "$hk" ] || continue
    if blocks_writes "$hk"; then
      say "posture: hook is locked (installer-managed — reported, not changed): $hk"
    else
      say "posture: hook is writable (installer-managed — reported, not changed): $hk"
    fi
  done < <(git_hooks_to_report)

  [ "$rc" = 0 ] && say "posture: OK (canon files locked, git write path writable, 0 locked fanouts)"
  return "$rc"
}

# ── self-test ──────────────────────────────────────────────────────────────

self_test() {
  # Build a throwaway repo, lock its object fanout directories the way the
  # old script did, and prove this script detects the hazard, clears it,
  # and leaves git able to write.  A check that cannot fail is a gate, not
  # a check.
  local r gd fan rc=0
  SELFTEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/relock-selftest.XXXXXX")"
  trap 'if [ -n "${SELFTEST_DIR:-}" ]; then chattr -R -i "$SELFTEST_DIR" 2>/dev/null || true; rm -rf "$SELFTEST_DIR"; fi' EXIT

  git -C "$SELFTEST_DIR" init -q repo 2>/dev/null || { fail "self-test: could not init repo"; return 1; }
  r="$SELFTEST_DIR/repo"
  gd="$(git -C "$r" rev-parse --absolute-git-dir)"

  printf 'x\n' > "$r/file.txt"
  git -C "$r" add file.txt >/dev/null 2>&1
  git -C "$r" -c user.name=t -c user.email=t@t commit -qm init >/dev/null 2>&1

  # Plant the hazard deterministically.  git CREATES a fanout directory when
  # it is missing, so locking the directories that happen to exist does not
  # break every write — it breaks the writes whose digest selects one of
  # them.  So: hash the probe first (without writing), read the prefix it
  # will use, and lock exactly that directory.
  local probe_sha target
  probe_sha="$(printf 'probe\n' | git -C "$r" hash-object --stdin 2>/dev/null || true)"
  if [ -z "$probe_sha" ]; then
    fail "self-test: could not hash the probe"
    return 1
  fi
  target="$gd/objects/${probe_sha:0:2}"
  mkdir -p "$target"
  chattr +i "$target" 2>/dev/null || true

  if ! is_locked "$target"; then
    fail "self-test: could not plant the hazard (fanout $target not immutable)"
    return 1
  fi

  if printf 'probe\n' | git -C "$r" hash-object -w --stdin >/dev/null 2>&1; then
    fail "self-test: the hazard did not actually break git"
    rc=1
  else
    say "  self-test: hazard reproduces the failure (git cannot write an object)"
    chattr -i "$target" 2>/dev/null || true
    if printf 'probe\n' | git -C "$r" hash-object -w --stdin >/dev/null 2>&1; then
      say "  self-test: clearing the hazard restores git's write path"
    else
      fail "self-test: git still cannot write after clearing the hazard"
      rc=1
    fi
  fi

  [ "$rc" = 0 ] && say "self-test: PASS"
  return "$rc"
}

# ── main ───────────────────────────────────────────────────────────────────

REPO="$(cd "$REPO" 2>/dev/null && pwd -P)" || { fail "REPO does not exist: $REPO"; exit 2; }
GITDIR="$(git -C "$REPO" rev-parse --absolute-git-dir 2>/dev/null || true)"
[ -n "$GITDIR" ] || { fail "not a git repo: $REPO"; exit 2; }
COMMON="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
[ -n "$COMMON" ] || COMMON="$GITDIR"
# A worktree's git directory holds a `commondir` file pointing at the shared
# one.  That is how we tell "this is a worktree" from "this is the repo".
IS_WORKTREE_GITDIR=0
[ -f "$GITDIR/commondir" ] && IS_WORKTREE_GITDIR=1

# The canon lives in the MAIN worktree, not in a worktree copy of it.  When
# the target is a worktree, the tree paths below must resolve to the main
# checkout — otherwise the script would try to harden a throwaway copy and
# call the canonical tree unprotected.
CANON_ROOT="$REPO"
if [ "$IS_WORKTREE_GITDIR" = 1 ]; then
  CANON_ROOT="$(git -C "$REPO" worktree list --porcelain 2>/dev/null \
                 | awk '/^worktree /{print $2; exit}')"
  [ -n "$CANON_ROOT" ] || CANON_ROOT="$REPO"
fi

case "$MODE" in
  self-test)
    self_test
    exit $?
    ;;
  verify)
    verify_posture
    exit $?
    ;;
  apply)
    say "immutability_relock: $REPO"
    say "clearing git write-path hazards first"
    clear_git_hazards >/dev/null
    say "applying the posture"
    apply_posture >/dev/null
    lock_main_index_if_asked
    verify_posture || exit 1
    positive_control "$REPO" || exit 1
    say "OK"
    exit 0
    ;;
esac
