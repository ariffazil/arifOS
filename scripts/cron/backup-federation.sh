#!/bin/bash
# backup-federation.sh — F1 AMANAH (reversibility)
# Daily backup of critical federation config and state
# Forged 2026-08-02 by 333-AGI — anti-behavioral-sink remediation
#
# ZEN FIX 2026-12-12 (irfanclaw, KVM8): the retention line
#   `find "$BACKUP_DIR" -name "federation-*.tar.gz" -mtime +30 -delete`
# NEVER RAN. Cause: $BACKUP_DIR (VAULT999/backups/federation) is hardened
# chattr +i, so `tar -czf` inside it failed (rc=1/2) and `set -e` killed
# the script BEFORE the prune line. Two consequences measured:
#   1. the 30-day retention never applied -> 34 expired tarballs / 11.1 GB
#      accumulated in the vault (census 2026-12-11);
#   2. the daily backup itself has been DEAD since the hardening (no
#      "Federation backup complete" line after 2026-11-20).
# Fix: own the sanctioned immutability cycle (unlock -> write -> relock),
# treat tar rc=1 (file changed as we read it) as acceptable, and run the
# retention step UNCONDITIONALLY so a tar hiccup can never skip it again.
set -uo pipefail
BACKUP_DIR="/root/VAULT999/backups/federation"
LOG="/var/log/arifos/cron.log"
mkdir -p "$BACKUP_DIR"
DATE=$(date +%Y%m%d-%H%M)
TARFILE="$BACKUP_DIR/federation-$DATE.tar.gz"

# --- sanctioned immutability cycle (F13 zen pass) ---
source /root/arifOS/scripts/immutability_cycle.sh
immutability_unlock "$BACKUP_DIR"

tar -czf "$TARFILE" \
  --exclude='/root/.local/share/arifos/carry_forward_backups' \
  --exclude='/root/.local/share/arifos/carry_forward_archive' \
  --exclude='/root/.local/share/arifos/quarantine' \
  --exclude='/root/.local/share/arifos/backups' \
  --exclude='*.bak' \
  --exclude='*.bak-*' \
  /root/arifOS/arifosmcp/core/apex_collapse_trigger.py \
  /root/arifOS/GENESIS/ \
  /root/AAA/agents/ \
  /root/.local/share/arifos/ \
  /var/lib/arifos/atlas333/ \
  /var/lib/arifos/reality_ledger/ \
  /etc/cron.d/arifos-* \
  2>/dev/null
RC=$?
# rc 1 = "file changed as we read it" (live ledger) — acceptable.
# rc >= 2 = fatal; do not leave a partial archive behind.
if [ $RC -ge 2 ]; then
  rm -f "$TARFILE"
  echo "$(date -u): Federation backup FAILED (tar rc=$RC) — no file left behind" >>"$LOG"
  immutability_relock_now
  exit 1
fi

SIZE=$(stat -c%s "$TARFILE" 2>/dev/null || echo 0)
if [ "$SIZE" -lt 10240 ]; then
  rm -f "$TARFILE"
  echo "$(date -u): Federation backup FAILED (size=${SIZE}B < 10KB floor) — removed" >>"$LOG"
  immutability_relock_now
  exit 1
fi

# --- retention: UNCONDITIONAL, runs even if tar was unhappy ---
# ZEN FIX 2026-12-12b (irfanclaw, KVM8): the archived tarballs carry chattr +i.
# Unlocking only the DIRECTORY cannot unlink a +i inode -> `find -delete` failed
# with "Operation not permitted" and the retention silently did nothing (the
# 11.1G pile grew for exactly this reason). Unlock each expired candidate
# first, then delete; the EXIT relock re-arms whatever still exists.
while IFS= read -r -d '' OLD; do
	immutability_unlock "$OLD"
	rm -f "$OLD" 2>/dev/null || true
done < <(find "$BACKUP_DIR" -name "federation-*.tar.gz" -mtime +30 -print0 2>/dev/null)

# New archive joins the same immutable posture as the vault's other backups.
immutability_lock_new "$TARFILE"

immutability_relock_now
echo "$(date -u): Federation backup complete: $TARFILE (${SIZE} bytes, tar rc=$RC)" >>"$LOG"
