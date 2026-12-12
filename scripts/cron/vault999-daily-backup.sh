#!/bin/bash
# vault999-daily-backup — F11 AUDITABILITY
# Daily tar.gz snapshot of the REAL VAULT999 (JSONL ledgers) to /root/VAULT999/backups/
# Forged 2026-08-02 by 333-AGI — anti-behavioral-sink remediation
# REPAIRED 2026-09-16 by 333-AGI — predecessor dumped a Postgres DB (role 'arifos',
#   db 'arifos_vault') that never existed on this host → 46 days of silent 0-byte
#   backups + "backup complete" log lines = integrity theater (F11 shadow failure).
#   Real vault = JSONL: /root/.local/share/arifos/vault999/ + /root/VAULT999/*.jsonl
set -uo pipefail
BACKUP_DIR="/root/VAULT999/backups"
LOG="/var/log/arifos/cron.log"
mkdir -p "$BACKUP_DIR" /var/log/arifos
# ZEN FIX 2026-12-12 (irfanclaw, KVM8): $BACKUP_DIR (VAULT999/backups) is
# hardened chattr +i, so tar could not write into it -> rc=2 -> "VAULT999
# backup FAILED" every day since the hardening (last ok: 2026-11-20), and the
# retention line below never ran. Own the sanctioned immutability cycle.
source /root/arifOS/scripts/immutability_cycle.sh
immutability_unlock "$BACKUP_DIR"
DATE=$(date +%Y%m%d)
TARGET="$BACKUP_DIR/vault999-$DATE.tar.gz"

# Snapshot the real ledgers. Exclude backups dir to avoid self-inclusion.
# tar rc 0 = clean; rc 1 = "file changed as we read it" (ledger active — acceptable);
# rc >= 2 = fatal.
tar -czf "$TARGET" \
	--exclude='backups' \
	--exclude='*.lock' \
	-C /root/.local/share/arifos vault999 \
	-C /root VAULT999 \
	2>>"$LOG"
RC=$?
if [ $RC -ge 2 ]; then
	rm -f "$TARGET"
	echo "$(date -u): VAULT999 backup FAILED (tar rc=$RC) — no file left behind" >>"$LOG"
	immutability_relock_now
	exit 1
fi

# Integrity floor: a valid ledger snapshot cannot be trivially small.
SIZE=$(stat -c%s "$TARGET" 2>/dev/null || echo 0)
if [ "$SIZE" -lt 10240 ]; then
	rm -f "$TARGET"
	echo "$(date -u): VAULT999 backup FAILED (size=${SIZE}B < 10KB floor) — removed" >>"$LOG"
	immutability_relock_now
	exit 1
fi

# Retention: 30 days of real backups; purge legacy 0-byte .sql theater.
# retention: UNCONDITIONAL (runs even if tar was unhappy)
# ZEN FIX 2026-12-12b (irfanclaw, KVM8): the archived tarballs carry chattr +i.
# Unlocking only the DIRECTORY cannot unlink a +i inode -> `find -delete` failed
# with "Operation not permitted" and the retention silently did nothing. Unlock
# each expired candidate first, then delete; the EXIT relock re-arms survivors.
while IFS= read -r -d '' OLD; do
	immutability_unlock "$OLD"
	rm -f "$OLD" 2>/dev/null || true
done < <(find "$BACKUP_DIR" -name "vault999-*.tar.gz" -mtime +30 -print0 2>/dev/null)
while IFS= read -r -d '' OLD; do
	immutability_unlock "$OLD"
	rm -f "$OLD" 2>/dev/null || true
done < <(find "$BACKUP_DIR" -name "vault999-*.sql" -size 0 -print0 2>/dev/null)

# New archive joins the same immutable posture as its +i siblings.
immutability_lock_new "$TARGET"

immutability_relock_now

echo "$(date -u): VAULT999 backup complete (${SIZE} bytes -> $TARGET) [rc=$RC]" >>"$LOG"
