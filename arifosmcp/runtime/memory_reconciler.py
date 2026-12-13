"""
memory_reconciler.py — Autonomous Background Reality-Veto Reconciliation Engine.

DITEMPA BUKAN DIBERI — Forged, not given.
Prime Directive:
    Reality(t+1) has veto power over Memory(t).
    A stored representation never outranks fresh, authenticated reality.

Canonical owner for:
    - P1-MEM-001: Background reality-veto periodic reconciliation
    - P1-MEM-002: Semantic vector layer (Qdrant) supersession synchronization
    - P1-MEM-003: Temporal graph edge retirement (respecting retired_888 status)

Architecture:
    PostgreSQL = canonical corrigible epistemic record
    Qdrant     = semantic retrieval index
    Graph      = temporal relationship projection (currently retired_888)
    VAULT999   = immutable witness
"""

import argparse
import asyncio
import hashlib
import json
import logging
import subprocess
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from arifosmcp.runtime.memory_store import (
    _PG_URL,
    _pg_fetch_pending_projections,
    _pg_mark_projection_synced,
    _pg_update_qdrant_id,
    execute_reality_veto,
    reality_veto_check,
)

logger = logging.getLogger("arifOS.memory_reconciler")
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")


# ── Built-in Re-Observable Reality Probes ────────────────────────────────────


def probe_git_head(repo_path: str = "/root/arifOS") -> dict[str, Any]:
    """Probe current git HEAD commit SHA."""
    try:
        head = subprocess.check_output(
            ["git", "-C", repo_path, "rev-parse", "HEAD"],
            text=True,
            timeout=5,
        ).strip()
        return {"git_head": head, "repo": repo_path, "observed_at": datetime.now(UTC).isoformat()}
    except Exception as exc:
        return {"error": str(exc), "repo": repo_path}


def probe_service_health(url: str = "http://127.0.0.1:8088/health") -> dict[str, Any]:
    """Probe live HTTP health endpoint."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        return {
            "service_health": data.get("service_health", "unknown"),
            "live_commit": data.get("live_commit", "unknown"),
            "runtime_drift": data.get("runtime_drift", None),
            "observed_at": datetime.now(UTC).isoformat(),
        }
    except Exception as exc:
        return {"error": str(exc), "url": url}


def probe_file_hash(file_path: str) -> dict[str, Any]:
    """Compute SHA256 of a local file."""
    try:
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return {
            "file_path": file_path,
            "sha256": h.hexdigest(),
            "observed_at": datetime.now(UTC).isoformat(),
        }
    except Exception as exc:
        return {"error": str(exc), "file_path": file_path}


def probe_systemd_status(service_name: str) -> dict[str, Any]:
    """Probe systemd service active status."""
    try:
        res = subprocess.check_output(
            ["systemctl", "is-active", service_name],
            text=True,
            timeout=5,
        ).strip()
        return {
            "service": service_name,
            "status": res,
            "observed_at": datetime.now(UTC).isoformat(),
        }
    except subprocess.CalledProcessError as e:
        return {
            "service": service_name,
            "status": e.output.strip(),
            "observed_at": datetime.now(UTC).isoformat(),
        }
    except Exception as exc:
        return {"error": str(exc), "service": service_name}


PROBE_REGISTRY: dict[str, Callable[..., dict[str, Any]]] = {
    "git_head": probe_git_head,
    "service_health": probe_service_health,
    "file_hash": probe_file_hash,
    "systemd_status": probe_systemd_status,
}


# ── Canonical Memory Reconciler ──────────────────────────────────────────────


class MemoryReconciler:
    """Continuously reconciles active stored memories against physical reality."""

    def __init__(
        self,
        pg_url: str | None = None,
        dry_run: bool = False,
    ):
        self.pg_url = pg_url or _PG_URL
        self.dry_run = dry_run
        self._projection_lock = asyncio.Lock()
        self.last_success_at: str | None = None

    async def fetch_active_claims(self, limit: int = 100) -> list[dict[str, Any]]:
        """Fetch active, un-superseded memory claims from PostgreSQL."""
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(self.pg_url, timeout=5, statement_cache_size=0)
        try:
            rows = await conn.fetch(
                """
                SELECT id, tier, text, metadata, qdrant_id, session_id, created_at
                FROM memory_store
                WHERE deleted_at IS NULL
                  AND (metadata->>'status' IS NULL
                       OR metadata->>'status' NOT IN ('superseded', 'revoked'))
                ORDER BY created_at DESC
                LIMIT $1
                """,
                limit,
            )
            claims = []
            for r in rows:
                meta = (
                    json.loads(r["metadata"])
                    if isinstance(r["metadata"], str)
                    else (r["metadata"] or {})
                )
                claims.append(
                    {
                        "id": str(r["id"]),
                        "tier": r["tier"],
                        "text": r["text"],
                        "metadata": meta,
                        "qdrant_id": str(r["qdrant_id"]) if r["qdrant_id"] else None,
                        "session_id": r["session_id"],
                        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    }
                )
            return claims
        finally:
            await conn.close()

    def evaluate_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        """Evaluate an individual claim against its probe contract."""
        meta = claim.get("metadata", {})
        contract = meta.get("probe_contract") or meta.get("probe")
        if not contract or not isinstance(contract, dict):
            # No re-observable contract registered
            return {"reconcilable": False, "reason": "no_probe_contract"}

        probe_type = contract.get("type")
        probe_fn = PROBE_REGISTRY.get(probe_type)
        if not probe_fn:
            return {"reconcilable": False, "reason": f"unknown_probe_type:{probe_type}"}

        probe_args = contract.get("args", {})
        fresh_obs = probe_fn(**probe_args)
        if "error" in fresh_obs:
            return {"reconcilable": False, "reason": f"probe_error:{fresh_obs['error']}"}

        # Stored expected value
        stored_values = (
            meta.get("expected_values") or meta.get("observed_reality") or meta.get("claim")
        )
        if not stored_values or not isinstance(stored_values, dict):
            stored_values = contract.get("expected", {})

        key_fields = contract.get("key_fields") or list(
            set(stored_values.keys()) & set(fresh_obs.keys())
        )
        veto_res = reality_veto_check(stored_values, fresh_obs, key_fields=key_fields)

        return {
            "reconcilable": True,
            "probe_type": probe_type,
            "stored_values": stored_values,
            "fresh_observation": fresh_obs,
            "veto_result": veto_res,
        }

    async def reconcile_single_claim(
        self,
        claim: dict[str, Any],
        eval_result: dict[str, Any],
        *,
        trace_id: str,
        objective_id: str,
    ) -> dict[str, Any]:
        """Apply reality veto if contradiction detected."""
        veto_res = eval_result.get("veto_result", {})
        if not veto_res.get("veto"):
            return {"status": "consistent", "claim_id": claim["id"]}

        reason = veto_res.get("reason", "reality_veto")
        if self.dry_run:
            logger.info("[DRY-RUN] Reality veto detected on claim %s: %s", claim["id"], reason)
            return {
                "status": "veto_detected_dry_run",
                "claim_id": claim["id"],
                "reason": reason,
                "fresh_observation": eval_result.get("fresh_observation"),
            }

        logger.info("Executing reality veto on claim %s: %s", claim["id"], reason)
        exec_res = await execute_reality_veto(
            stored_memory_id=claim["id"],
            stored_claim=eval_result.get("stored_values", {}),
            fresh_observation=eval_result.get("fresh_observation", {}),
            actor_id="memory_reconciler",
            session_id="session-reconcile-daemon",
            trace_id=trace_id,
            objective_id=objective_id,
            reason=reason,
        )

        return {
            "status": "veto_executed",
            "claim_id": claim["id"],
            "reason": reason,
            "execution": exec_res,
        }

    async def reconcile_projections(
        self,
        *,
        limit: int = 50,
        max_retries: int = 3,
        backoff_s: float = 0.05,
    ) -> dict[str, Any]:
        """Bounded, lock-protected, idempotent canonical PG -> Qdrant projection reconciliation."""
        if self._projection_lock.locked():
            return {
                "status": "SKIPPED_LOCKED",
                "synced_inserts": 0,
                "synced_supersessions": 0,
                "pending_count": 0,
                "oldest_pending_age_s": 0.0,
                "failed_count": 0,
                "degraded": False,
                "last_success_at": self.last_success_at,
                "errors": [],
            }

        async with self._projection_lock:
            now = datetime.now(UTC)
            try:
                pending = await _pg_fetch_pending_projections(limit=max(1, min(limit, 500)))
            except Exception as exc:
                logger.warning("Projection fetch failed (degraded): %s", exc)
                return {
                    "status": "DEGRADED",
                    "synced_inserts": 0,
                    "synced_supersessions": 0,
                    "pending_count": 0,
                    "oldest_pending_age_s": 0.0,
                    "failed_count": 1,
                    "degraded": True,
                    "last_success_at": self.last_success_at,
                    "errors": [str(exc)],
                }

            oldest_age_s = 0.0
            for row in pending:
                ts = row.get("created_at") or row.get("recorded_at")
                if isinstance(ts, str):
                    try:
                        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    except ValueError:
                        ts = None
                if isinstance(ts, datetime):
                    dt = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
                    age = max(0.0, (now - dt).total_seconds())
                    if age > oldest_age_s:
                        oldest_age_s = age

            if self.dry_run:
                return {
                    "status": "DRY_RUN",
                    "synced_inserts": 0,
                    "synced_supersessions": 0,
                    "pending_count": len(pending),
                    "oldest_pending_age_s": round(oldest_age_s, 3),
                    "failed_count": 0,
                    "degraded": False,
                    "last_success_at": self.last_success_at,
                    "errors": [],
                }

            from arifosmcp.memory.vector_memory_qdrant import (  # noqa: PLC0415
                vector_store,
                vector_sync_lifecycle,
            )

            synced_inserts = 0
            synced_supersessions = 0
            failed_count = 0
            errors: list[str] = []

            for row in pending:
                mid = str(row["id"])
                meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
                superseded_by = row.get("superseded_by") or meta.get("superseded_by")
                deleted_at = row.get("deleted_at")
                needs_lifecycle = bool(superseded_by or deleted_at)

                last_err: str | None = None
                ok_row = False
                for attempt in range(max(1, max_retries)):
                    try:
                        if needs_lifecycle:
                            lstatus = str(meta.get("lifecycle_status") or ("RETRACTED" if meta.get("resolution_kind") == "retract" else "SUPERSEDED")).upper()
                            res = vector_sync_lifecycle(
                                memory_id=mid,
                                point_id=row.get("qdrant_id"),
                                lifecycle_status=lstatus,
                                superseded_by=str(superseded_by) if superseded_by else None,
                                reason=meta.get("supersession_reason"),
                                now_iso=meta.get("superseded_at"),
                            )
                            if res.get("ok"):
                                await _pg_mark_projection_synced(mid, "indexed")
                                synced_supersessions += 1
                                ok_row = True
                                break
                            last_err = str(res.get("error") or "vector_sync_lifecycle failed")
                        else:
                            prov = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
                            store_meta = {
                                **meta,
                                "memory_id": mid,
                                "tier": row.get("tier") or meta.get("tier_hint") or "L3",
                                "actor_id": prov.get("actor_id") or meta.get("actor_id") or "",
                                "principal_id": meta.get("principal_id") or prov.get("principal_id") or "",
                                "valid_at": (
                                    row["valid_at"].isoformat() if isinstance(row.get("valid_at"), datetime)
                                    else meta.get("valid_at")
                                ),
                                "recorded_at": (
                                    row["recorded_at"].isoformat() if isinstance(row.get("recorded_at"), datetime)
                                    else meta.get("recorded_at")
                                ),
                                "kernel_seal": True,
                            }
                            res = await vector_store(
                                content=row.get("text") or "",
                                metadata=store_meta,
                                session_id=row.get("session_id") or "",
                                actor_id=store_meta["actor_id"],
                                point_id=mid,
                            )
                            pid = res.get("point_id") or res.get("qdrant_id")
                            if res.get("ok") and pid:
                                await _pg_update_qdrant_id(mid, str(pid))
                                synced_inserts += 1
                                ok_row = True
                                break
                            last_err = str(res.get("error") or "vector_store failed")
                    except Exception as exc:
                        last_err = str(exc)

                    if attempt + 1 < max_retries and backoff_s > 0:
                        await asyncio.sleep(backoff_s * (2**attempt))

                if not ok_row:
                    failed_count += 1
                    if last_err:
                        errors.append(f"{mid}: {last_err}")

            remaining = max(0, len(pending) - synced_inserts - synced_supersessions)
            if failed_count == 0:
                self.last_success_at = datetime.now(UTC).isoformat()

            return {
                "status": "DEGRADED" if failed_count > 0 else "COMPLETED",
                "synced_inserts": synced_inserts,
                "synced_supersessions": synced_supersessions,
                "pending_count": remaining,
                "oldest_pending_age_s": round(oldest_age_s, 3),
                "failed_count": failed_count,
                "degraded": failed_count > 0,
                "last_success_at": self.last_success_at,
                "errors": errors,
            }

    async def run(
        self,
        *,
        limit: int = 100,
        trace_id: str | None = None,
        objective_id: str = "obj-memory-homeostasis",
        include_projections: bool = True,
    ) -> dict[str, Any]:
        """Run full reconciliation pass across stored memory claims + projections."""
        start_t = time.time()
        tid = trace_id or f"trc-reconcile-{int(time.time())}"

        projection_report: dict[str, Any] | None = None
        if include_projections:
            projection_report = await self.reconcile_projections(limit=limit)

        claims: list[dict[str, Any]] = []
        claims_error: str | None = None
        try:
            claims = await self.fetch_active_claims(limit=limit)
        except Exception as exc:
            claims_error = str(exc)
            logger.debug("fetch_active_claims skipped/degraded: %s", exc)

        scanned = len(claims)
        evaluated = 0
        consistent = 0
        vetoes = 0
        details = []

        for claim in claims:
            res = self.evaluate_claim(claim)
            if not res.get("reconcilable"):
                continue

            evaluated += 1
            action_res = await self.reconcile_single_claim(
                claim,
                res,
                trace_id=tid,
                objective_id=objective_id,
            )

            if action_res.get("status") == "consistent":
                consistent += 1
            elif "veto" in action_res.get("status", ""):
                vetoes += 1
                details.append(action_res)

        elapsed = round(time.time() - start_t, 3)
        degraded = bool((projection_report or {}).get("degraded")) or (claims_error is not None and not projection_report)
        summary = {
            "status": "degraded" if degraded else "completed",
            "dry_run": self.dry_run,
            "scanned_claims": scanned,
            "evaluated_claims": evaluated,
            "consistent_claims": consistent,
            "vetoes_triggered": vetoes,
            "projection_reconciliation": projection_report,
            "claims_error": claims_error,
            "trace_id": tid,
            "objective_id": objective_id,
            "duration_seconds": elapsed,
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "details": details,
        }
        logger.info(
            "Reconciliation pass complete: scanned=%d evaluated=%d consistent=%d vetoes=%d (%ss)",
            scanned,
            evaluated,
            consistent,
            vetoes,
            elapsed,
        )
        return summary


# ── CLI ──────────────────────────────────────────────────────────────────────


async def _main():
    parser = argparse.ArgumentParser(description="arifOS Memory Reconciler")
    parser.add_argument(
        "--dry-run", action="store_true", help="Detect contradictions without superseding"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Execute reality veto on contradictions"
    )
    parser.add_argument("--limit", type=int, default=100, help="Max claims to scan")
    parser.add_argument("--trace-id", type=str, default=None, help="Custom trace ID")
    args = parser.parse_args()

    dry_run = not args.apply
    reconciler = MemoryReconciler(dry_run=dry_run)
    report = await reconciler.run(limit=args.limit, trace_id=args.trace_id)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(_main())
