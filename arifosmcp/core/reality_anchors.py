"""
arifosmcp/core/reality_anchors.py — Z5 Reality Anchor Injection
══════════════════════════════════════════════════════════════════

Breaks the strange-loop pattern where kernel tools reference only
internal state. Each anchor forces a tool to touch external reality:

  INIT   → VPS snapshot (load, mem, disk, organ SHAs)
  OBSERVE → hash-verified evidence persisted to disk
  JUDGE  → falsifiable prediction included in reality ledger
  SEAL   → observation hash + VPS delta since init

Design: non-blocking, fail-safe. Anchor failure never blocks governance.
DITEMPA BUKAN DIBERI — Forged, Not Given
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("arifos.reality_anchors")

# FHS canon (FI-008 repair, 2026-09-20). Same ProtectHome=read-only constraint
# as reality_ledger_writer.py: a /root path is unwritable for User=arifos.
# This mkdir() runs at IMPORT time, so an absent directory is an import-time
# landmine rather than a swallowed warning — it must point at a writable path.
# Override with ARIFOS_REALITY_EVIDENCE_DIR.
EVIDENCE_DIR = Path(
    os.getenv(
        "ARIFOS_REALITY_EVIDENCE_DIR",
        "/var/lib/arifos/reality_ledger/evidence",
    )
)
EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

# Organ source paths for SHA drift detection
_ORGAN_SRCS: dict[str, str] = {
    "arifos": "/root/arifOS",
    "aforge": "/root/A-FORGE",
    "aaa": "/root/AAA",
    "geox": "/opt/geox" if Path("/opt/geox/.git").exists() else "/root/GEOX",
    "wealth": "/root/WEALTH",
    "well": "/root/WELL",
}


# ═══════════════════════════════════════════════════════════════════
# ANCHOR 1: INIT — VPS Snapshot
# ═══════════════════════════════════════════════════════════════════


_CONSENSUS_CACHE: dict[str, Any] = {"ts": 0.0, "value": None}

# WELL contract: self-report older than 4h is NOT_RECENT, not a health failure.
# Do not inject biometrics to manufacture freshness.
_SELF_REPORT_STALE_S = 4 * 3600


def well_consensus_view(wd: dict[str, Any]) -> dict[str, Any]:
    """Read a WELL /health body. Stale self-report is not a contest.

    WELL F13 ruling W (2026-11-20, server.py health_handler): top-level
    status = organ health only; substrate freshness lives in freshness_band
    / human_lanes. So:
      - organ status DEGRADED/UNHEALTHY/CRITICAL -> genuine disagreement
        (a real contradiction keeps alarming, even alongside staleness),
      - self-report older than _SELF_REPORT_STALE_S (4h) -> human_unconfirmed
        (no disagreement, no biometric nag),
      - fresh -> aligned, no flags.
    """
    w_fresh = str(wd.get("freshness_band") or "").upper()
    w_stat = str(wd.get("status") or "UNKNOWN").upper()
    well_state = f"{w_stat}/{w_fresh}" if w_fresh else w_stat
    lanes = wd.get("human_lanes") or {}
    sr = (lanes.get("lanes") or {}).get("self_report") or {}
    age = sr.get("age_seconds")
    sr_band = str(sr.get("freshness_band") or "").upper()
    organ_bad = w_stat in {"DEGRADED", "UNHEALTHY", "CRITICAL"}
    # Top-level EXPIRED = state.json self-report older than WELL_STALE_AFTER_S
    # (14400s = 4h) or an age WELL could not witness (fail-closed EXPIRED).
    # Either way the human side is unconfirmed, not contradicted.
    stale_self = (
        w_fresh == "EXPIRED"
        or sr_band in {"EXPIRED", "NOT_RECENT"}
        or (
            isinstance(age, (int, float))
            and not isinstance(age, bool)
            and age > _SELF_REPORT_STALE_S
        )
    )
    if organ_bad:
        return {
            "well_state": well_state,
            "disagreement": f"WELL={well_state}",
            "human_unconfirmed": False,
        }
    if stale_self:
        return {
            "well_state": well_state,
            "disagreement": None,
            "human_unconfirmed": True,
        }
    return {"well_state": well_state, "disagreement": None, "human_unconfirmed": False}


def probe_federation_consensus(
    kernel_substrate: str = "HEALTHY", ttl_s: float = 30.0
) -> dict[str, Any]:
    """Cross-organ consensus check (F2/RSI 2026-12-06): returns CONTESTED when
    FRAME drift or WELL readiness disagrees with kernel substrate health."""
    now_t = time.time()
    if _CONSENSUS_CACHE["value"] is not None and (now_t - _CONSENSUS_CACHE["ts"]) < ttl_s:
        return dict(_CONSENSUS_CACHE["value"])
    import urllib.request

    frame_state = "UNKNOWN"
    well_state = "UNKNOWN"
    disagreements: list[str] = []
    human_unconfirmed = False

    try:
        with urllib.request.urlopen("http://127.0.0.1:18085/frame/drift", timeout=2.0) as r:
            fd = json.loads(r.read().decode("utf-8", errors="replace"))
            frame_state = str(
                fd.get("overall_verdict") or fd.get("drift_status") or "UNKNOWN"
            ).upper()
            _n_drifts = int(fd.get("total_drifts") or 0)
            if frame_state in ("DEGRADING", "DEGRADED", "DRIFTING", "CRITICAL"):
                disagreements.append(
                    f"FRAME={frame_state} ({_n_drifts} drifts) vs kernel_substrate={kernel_substrate}"
                )
    except Exception:
        pass

    try:
        with urllib.request.urlopen("http://127.0.0.1:18083/health", timeout=1.5) as r:
            wd = json.loads(r.read().decode("utf-8", errors="replace"))
            view = well_consensus_view(wd)
            well_state = view["well_state"]
            human_unconfirmed = bool(view["human_unconfirmed"])
            if view["disagreement"]:
                disagreements.append(
                    f"{view['disagreement']} vs kernel_substrate={kernel_substrate}"
                )
    except Exception:
        human_unconfirmed = False

    ks = str(kernel_substrate or "UNKNOWN").upper()
    if human_unconfirmed and not disagreements and ks == "HEALTHY":
        state = "ALIGNED (human unconfirmed)"
    elif disagreements and ks == "HEALTHY":
        state = "CONTESTED"
    elif frame_state == "UNKNOWN" and well_state == "UNKNOWN":
        state = "UNKNOWN"
    elif disagreements:
        state = "DEGRADED_AGREED"
    else:
        state = "ALIGNED"

    res = {
        "state": state,
        "kernel_substrate": ks,
        "frame": frame_state,
        "well": well_state,
        "disagreements": disagreements,
    }
    _CONSENSUS_CACHE["ts"] = now_t
    _CONSENSUS_CACHE["value"] = res
    return dict(res)


def vps_snapshot() -> dict[str, Any]:
    """Capture live VPS state at init time. Non-blocking, fail-safe."""
    snap: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "hostname": "",
        "load_1m": -1.0,
        "mem_used_pct": -1.0,
        "disk_used_pct": -1.0,
        "organ_shas": {},
        "federation_consensus": probe_federation_consensus("HEALTHY"),
        "snapshot_hash": "",
        # F2 TRUTH fix 2026-10-16: explicit semantic labels so a consumer
        # can disambiguate vps_snapshot.organ_shas.* from software_release.*
        # without a separate docs read. Audit ticket: arif_init_source_commit
        # labelling. The two surface area represent DIFFERENT identity
        # claims — VPS snapshot is the live disk HEAD; software_release is
        # the deployed binary's source stamp at build time.
        "_field_semantics": {
            "timestamp": (
                "ISO-8601 UTC when this snapshot was captured. May differ from "
                "software_release.service_started_at by seconds."
            ),
            "hostname": "Live OS hostname (from socket.gethostname()).",
            "load_1m": "OS 1-minute load average (os.getloadavg()). -1.0 if unavailable.",
            "mem_used_pct": "Memory used percent (1 - MemAvailable/MemTotal). -1.0 if unavailable.",
            "disk_used_pct": "Root filesystem used percent. -1.0 if unavailable.",
            "organ_shas": (
                "Map of organ_repo -> live .git/HEAD short SHA (first 7 chars). "
                "This is the LIVE REPOSITORY HEAD on disk — NOT the deployed "
                "binary's source SHA. Compare against software_release.source_commit "
                "to detect kernel/source drift (a real failure class: deployed "
                "binary newer or older than source checkout)."
            ),
            "snapshot_hash": (
                "First-16-chars SHA-256 of the snapshot dict itself, for "
                "deterministic seal reference."
            ),
        },
    }
    try:
        import socket

        snap["hostname"] = socket.gethostname()
    except Exception:
        pass
    try:
        snap["load_1m"] = round(os.getloadavg()[0], 2)
    except Exception:
        pass
    try:
        with open("/proc/meminfo") as f:
            meminfo = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
            total = meminfo.get("MemTotal", 1)
            avail = meminfo.get("MemAvailable", 0)
            snap["mem_used_pct"] = round((1 - avail / total) * 100, 1)
    except Exception:
        pass
    try:
        st = os.statvfs("/")
        snap["disk_used_pct"] = round((1 - st.f_bavail / st.f_blocks) * 100, 1)
    except Exception:
        pass
    # Organ git SHAs (fast — just HEAD)
    for organ, path in _ORGAN_SRCS.items():
        try:
            head_file = Path(path) / ".git" / "HEAD"
            if head_file.exists():
                content = head_file.read_text().strip()
                if content.startswith("ref:"):
                    ref_path = Path(path) / ".git" / content[5:]
                    if ref_path.exists():
                        snap["organ_shas"][organ] = ref_path.read_text().strip()[:7]
                    else:
                        snap["organ_shas"][organ] = "packed"
                else:
                    snap["organ_shas"][organ] = content[:7]
            else:
                snap["organ_shas"][organ] = "no-git"
        except Exception:
            snap["organ_shas"][organ] = "error"
    # Deterministic hash of the snapshot (for seal reference)
    try:
        raw = json.dumps(snap, sort_keys=True, default=str)
        snap["snapshot_hash"] = hashlib.sha256(raw.encode()).hexdigest()[:16]
    except Exception:
        pass
    return snap


# ═══════════════════════════════════════════════════════════════════
# ANCHOR 2: OBSERVE — Hash-Verified Evidence Persistence
# ═══════════════════════════════════════════════════════════════════


def persist_evidence(
    observation: dict[str, Any],
    *,
    source: str = "arif_observe",
    session_id: str = "",
) -> dict[str, str]:
    """Write observation to disk with SHA-256. Returns {path, hash, ts}.

    Non-blocking: returns empty dict on failure.
    """
    try:
        ts = datetime.now(timezone.utc)
        ts_str = ts.strftime("%Y%m%dT%H%M%S")
        evidence_id = hashlib.sha256(
            json.dumps(observation, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]

        record = {
            "evidence_id": evidence_id,
            "timestamp": ts.isoformat(),
            "source": source,
            "session_id": session_id,
            "observation": observation,
        }
        raw = json.dumps(record, sort_keys=True, default=str)
        record["sha256"] = hashlib.sha256(raw.encode()).hexdigest()

        filename = f"{ts_str}_{source}_{evidence_id}.json"
        path = EVIDENCE_DIR / filename
        path.write_text(json.dumps(record, indent=2, default=str))

        return {
            "evidence_id": evidence_id,
            "path": str(path),
            "sha256": record["sha256"],
            "timestamp": ts.isoformat(),
        }
    except Exception as e:
        logger.debug(f"persist_evidence failed (non-blocking): {e}")
        return {}


# ═══════════════════════════════════════════════════════════════════
# ANCHOR 3: JUDGE — Falsifiable Prediction Extraction
# ═══════════════════════════════════════════════════════════════════


def extract_prediction(
    judge_result: dict[str, Any],
    prediction_schema: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Extract falsifiable predictions from judge output.

    Returns a dict of {prediction_key: predicted_value} that can be
    checked against future observations. Empty dict if none found.
    """
    predictions: dict[str, Any] = {}
    try:
        # Look for explicit prediction fields in the result
        for key in ("predicted_state", "predictions", "l3_predictions"):
            if key in judge_result and isinstance(judge_result[key], dict):
                predictions.update(judge_result[key])

        # Extract from apex_scalars if present (these ARE predictions)
        apex = judge_result.get("apex_scalars", {})
        if isinstance(apex, dict):
            for k in ("g_score", "delta_S", "omega", "psi_le"):
                if k in apex:
                    predictions[f"apex.{k}"] = apex[k]

        # Extract from vitals if present
        vitals = judge_result.get("vitals", {})
        if isinstance(vitals, dict):
            for k in ("cpu_pct", "mem_pct", "fq"):
                if k in vitals:
                    predictions[f"vitals.{k}"] = vitals[k]
    except Exception:
        pass
    return predictions


# ═══════════════════════════════════════════════════════════════════
# ANCHOR 4: SEAL — Observation Hash + VPS Delta
# ═══════════════════════════════════════════════════════════════════


def seal_reality_context(
    init_snapshot_hash: str = "",
    evidence_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build reality context for seal: current VPS delta + evidence refs.

    Compares current state against init snapshot hash to detect drift.
    """
    ctx: dict[str, Any] = {
        "seal_timestamp": datetime.now(timezone.utc).isoformat(),
        "init_snapshot_hash": init_snapshot_hash or "none",
        "current_snapshot_hash": "",
        "vps_drift": False,
        "evidence_refs": evidence_ids or [],
    }
    try:
        current = vps_snapshot()
        ctx["current_snapshot_hash"] = current.get("snapshot_hash", "")
        if init_snapshot_hash and ctx["current_snapshot_hash"]:
            ctx["vps_drift"] = ctx["current_snapshot_hash"] != init_snapshot_hash
    except Exception:
        pass
    return ctx
