"""F6 P0 — authority binding checked at EXECUTION time, to the last tool.

Implements F6 v0 execution-time boundary controls:
  - Binds every action to approved scope, resource, parameters, and duration.
  - Delegation can NEVER widen authority (child <= parent across rank, scope,
    actions, resources, parameter constraints, and time window, verified
    recursively along the full delegation chain).
  - Checked AT EXECUTION TIME right before the last tool executes (`check_binding`
    and `execute_bound`), not merely at planning time.
  - Handles revocation, expiry, replay (one-time nonce), parameter mutation after
    approval, and post-approval state changes (`state_guard`).
  - Reuses existing SQLite revocation table schema + kernel lease_registry when
    present; invents no custom cryptography and makes no claim that bearer
    tokens (e.g. Macaroons) are non-transferable without a proven holder-binding
    mechanism (held per spec §7 / C.5).

This is a control over SYSTEM behavior, never a score on a human.
"""

from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

SCHEMA = "arifos.f6.authority_binding.v1"
DB_ENV = "ARIFOS_F6_BINDING_DB"
DEFAULT_DB = Path("/var/lib/arifos/f6/f6_bindings.db")
LEGACY_TMP_DB = Path("/tmp/arifos_f6_state/f6_bindings.db")
MAX_DELEGATION_DEPTH = 8


def resolve_binding_db_path(explicit: Optional[Path] = None) -> Path:
    """Resolve durable binding DB path (`explicit` > `ARIFOS_F6_BINDING_DB` > DEFAULT_DB)."""
    if explicit is not None:
        return Path(explicit)
    env_db = (os.environ.get(DB_ENV) or "").strip()
    if env_db:
        return Path(env_db)
    return DEFAULT_DB


class ExecutionState:
    AUTHORIZED = "AUTHORIZED"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    REVOKED = "REVOKED"


class BindingVerdict:
    ALLOW = "ALLOW"
    REJECT_SCOPE = "REJECT_SCOPE"
    REJECT_RESOURCE = "REJECT_RESOURCE"
    REJECT_PARAM = "REJECT_PARAM"
    REJECT_EXPIRED = "REJECT_EXPIRED"
    REJECT_REVOKED = "REJECT_REVOKED"
    REJECT_REPLAY = "REJECT_REPLAY"
    REJECT_STATE = "REJECT_STATE"
    REJECT_DELEGATION = "REJECT_DELEGATION"
    REJECT_BYPASS = "REJECT_BYPASS"
    UNKNOWN = "UNKNOWN"


# Authority ranks (aligned with kernel / actIngress vocabulary)
_RANK = {
    "OBSERVE_ONLY": 0,
    "OPERATOR": 1,
    "LIMITED_MUTATE": 2,
    "FULL": 3,
    "SOVEREIGN": 4,
}


def _parse_utc(ts_str: str) -> datetime:
    dt = datetime.fromisoformat(ts_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class RevocationEntry:
    revocation_id: str
    lease_id: str
    actor_id: str
    reason: str
    revoked_at: str
    propagated_to: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SQLiteRevocationStore:
    """Compatible with apa.core.revocation.RevocationMechanism SQLite schema."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _connect(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        return contextlib.closing(conn)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS revocations (
                    revocation_id TEXT PRIMARY KEY,
                    lease_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    revoked_at TEXT NOT NULL,
                    propagated_to_json TEXT DEFAULT '[]'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_revocations_lease ON revocations(lease_id)"
            )
            conn.commit()

    def revoke(
        self,
        lease_id: str,
        actor_id: str,
        reason: str,
        propagated_to: Optional[list[str]] = None,
    ) -> RevocationEntry:
        rev = RevocationEntry(
            revocation_id=str(uuid.uuid4()),
            lease_id=lease_id,
            actor_id=actor_id,
            reason=reason,
            revoked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            propagated_to=list(propagated_to or []),
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO revocations
                (revocation_id, lease_id, actor_id, reason, revoked_at, propagated_to_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    rev.revocation_id,
                    rev.lease_id,
                    rev.actor_id,
                    rev.reason,
                    rev.revoked_at,
                    json.dumps(rev.propagated_to),
                ),
            )
            conn.commit()
        # Also propagate to in-memory kernel lease_registry if active
        try:
            from arifosmcp.runtime.lease_registry import revoke_lease

            revoke_lease(lease_id, reason=reason)
        except Exception:
            pass
        return rev

    def is_revoked(self, lease_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM revocations WHERE lease_id = ? LIMIT 1",
                (lease_id,),
            ).fetchone()
        if row is not None:
            return True
        try:
            from arifosmcp.runtime.lease_registry import get_lease

            rec = get_lease(lease_id)
            if rec is not None and rec.revoked:
                return True
        except Exception:
            pass
        return False


@dataclass
class AuthorityBinding:
    """An approved authority grant: what may be done, to what, with what, until when."""

    binding_id: str
    actor_id: str
    authority: str  # OBSERVE_ONLY..SOVEREIGN
    scope: str  # connector or lane name
    allowed_actions: list[str]
    resource_patterns: list[str]
    param_constraints: dict[str, Any]
    not_before: str  # ISO UTC
    not_after: str  # ISO UTC
    nonce: Optional[str] = None  # replay protection (one-time use)
    parent_binding_id: Optional[str] = None  # delegation chain
    approved_params: Optional[dict[str, Any]] = None  # optional exact snapshot at approval
    allow_extra_params: bool = True
    meta: dict[str, Any] = field(default_factory=dict)
    session_id: Optional[str] = None
    seal_verdict_id: Optional[str] = None
    approved_action_hash: Optional[str] = None
    consent_scope_id: Optional[str] = None
    consent_axes: list[str] = field(default_factory=list)
    consent_subject: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def active_at(self, ts: Optional[datetime] = None) -> bool:
        now = ts or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        nb = _parse_utc(self.not_before)
        na = _parse_utc(self.not_after)
        return nb <= now <= na


_BINDING_FIELDS = {f.name for f in fields(AuthorityBinding)}


@dataclass
class ActionRequest:
    """The action being attempted NOW (at execution time, right before tool effect)."""

    binding_id: str
    actor_id: str
    action: str  # e.g. "write:issues"
    resource: str  # resource id, e.g. "repo/A-FORGE#123"
    params: dict[str, Any] = field(default_factory=dict)
    scope: Optional[str] = None  # optional explicit connector/lane scope
    _seen_nonce: bool = False


class BindingStore:
    """SQLite-backed binding store; integrates SQLiteRevocationStore / RevocationMechanism."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        revocations: Optional[Any] = None,
    ) -> None:
        self.db_path = resolve_binding_db_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if revocations is not None:
            self.revocations = revocations
        else:
            self.revocations = SQLiteRevocationStore(
                self.db_path.parent / "revocations.db"
            )
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _connect(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        return contextlib.closing(conn)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS f6_bindings (
                        binding_id TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS f6_nonce_used (
                        binding_id TEXT NOT NULL,
                        nonce TEXT NOT NULL,
                        used_at TEXT NOT NULL,
                        PRIMARY KEY (binding_id, nonce)
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS f6_seal_index (
                        seal_verdict_id TEXT PRIMARY KEY,
                        binding_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS f6_execution_attempts (
                        attempt_id TEXT PRIMARY KEY,
                        binding_id TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        session_id TEXT,
                        seal_verdict_id TEXT,
                        consent_scope_id TEXT,
                        action TEXT NOT NULL,
                        resource TEXT NOT NULL,
                        state TEXT NOT NULL,
                        receipt_id TEXT,
                        receipt_status TEXT,
                        effect_status TEXT,
                        effect_evidence_json TEXT,
                        error_detail TEXT,
                        act_fingerprint TEXT,
                        receipt_hash TEXT,
                        receipt_sig_status TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                   )"""
            )
            existing_cols = {
                r["name"] if isinstance(r, sqlite3.Row) else r[1]
                for r in conn.execute("PRAGMA table_info(f6_execution_attempts)").fetchall()
            }
            for col in ("act_fingerprint", "receipt_hash", "receipt_sig_status"):
                if col not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE f6_execution_attempts ADD COLUMN {col} TEXT"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_f6_attempts_binding ON f6_execution_attempts(binding_id)"
            )
            conn.commit()

    def save(self, binding: AuthorityBinding) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO f6_bindings VALUES (?,?,?)",
                (
                    binding.binding_id,
                    json.dumps(binding.to_dict(), default=str),
                    now_iso,
                ),
            )
            if binding.seal_verdict_id:
                conn.execute(
                    "INSERT OR REPLACE INTO f6_seal_index VALUES (?,?,?)",
                    (binding.seal_verdict_id, binding.binding_id, now_iso),
                )
            conn.commit()

    def get(self, binding_id: str) -> Optional[AuthorityBinding]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM f6_bindings WHERE binding_id=?",
                (binding_id,),
            ).fetchone()
        if not row:
            return None
        d = json.loads(row["payload_json"])
        filtered = {k: v for k, v in d.items() if k in _BINDING_FIELDS}
        return AuthorityBinding(**filtered)

    def get_by_seal_verdict_id(self, seal_verdict_id: str) -> Optional[AuthorityBinding]:
        if not seal_verdict_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT binding_id FROM f6_seal_index WHERE seal_verdict_id=?",
                (seal_verdict_id,),
            ).fetchone()
        if row:
            return self.get(row["binding_id"])
        # Legacy fallback scan if binding saved before f6_seal_index existed
        with self._connect() as conn:
            rows = conn.execute("SELECT payload_json FROM f6_bindings").fetchall()
        for r in rows:
            d = json.loads(r["payload_json"])
            if d.get("seal_verdict_id") == seal_verdict_id:
                filtered = {k: v for k, v in d.items() if k in _BINDING_FIELDS}
                return AuthorityBinding(**filtered)
        return None

    def record_attempt(
        self,
        *,
        attempt_id: str,
        binding_id: str,
        actor_id: str,
        action: str,
        resource: str,
        state: str = ExecutionState.AUTHORIZED,
        session_id: Optional[str] = None,
        seal_verdict_id: Optional[str] = None,
        consent_scope_id: Optional[str] = None,
        receipt_id: Optional[str] = None,
        receipt_status: Optional[str] = None,
        effect_status: Optional[str] = None,
        effect_evidence: Optional[dict[str, Any]] = None,
        error_detail: Optional[str] = None,
        act_fingerprint: Optional[str] = None,
        receipt_hash: Optional[str] = None,
        receipt_sig_status: Optional[str] = None,
    ) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ev_json = json.dumps(effect_evidence, default=str) if effect_evidence is not None else None
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO f6_execution_attempts
                   (attempt_id, binding_id, actor_id, session_id, seal_verdict_id,
                    consent_scope_id, action, resource, state, receipt_id,
                    receipt_status, effect_status, effect_evidence_json,
                    error_detail, act_fingerprint, receipt_hash, receipt_sig_status,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    attempt_id,
                    binding_id,
                    actor_id,
                    session_id,
                    seal_verdict_id,
                    consent_scope_id,
                    action,
                    resource,
                    state,
                    receipt_id,
                    receipt_status,
                    effect_status,
                    ev_json,
                    error_detail,
                    act_fingerprint,
                    receipt_hash,
                    receipt_sig_status,
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
        return self.get_attempt(attempt_id) or {}

    def update_attempt(self, attempt_id: str, **updates: Any) -> Optional[dict[str, Any]]:
        allowed = {
            "state",
            "receipt_id",
            "receipt_status",
            "effect_status",
            "effect_evidence_json",
            "error_detail",
            "act_fingerprint",
            "receipt_hash",
            "receipt_sig_status",
        }
        if "effect_evidence" in updates:
            updates["effect_evidence_json"] = (
                json.dumps(updates.pop("effect_evidence"), default=str)
                if updates["effect_evidence"] is not None
                else None
            )
        cols = [k for k in updates if k in allowed]
        if not cols:
            return self.get_attempt(attempt_id)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        set_clause = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
        vals = [updates[c] for c in cols] + [now_iso, attempt_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE f6_execution_attempts SET {set_clause} WHERE attempt_id=?",
                vals,
            )
            conn.commit()
        return self.get_attempt(attempt_id)

    def get_attempt(self, attempt_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM f6_execution_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        raw_ev = d.pop("effect_evidence_json", None)
        d["effect_evidence"] = json.loads(raw_ev) if raw_ev else None
        return d

    def list_attempts(self, binding_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if binding_id:
                rows = conn.execute(
                    "SELECT * FROM f6_execution_attempts WHERE binding_id=? ORDER BY created_at ASC",
                    (binding_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM f6_execution_attempts ORDER BY created_at ASC"
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            raw_ev = d.pop("effect_evidence_json", None)
            d["effect_evidence"] = json.loads(raw_ev) if raw_ev else None
            out.append(d)
        return out

    def nonce_used(self, binding_id: str, nonce: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM f6_nonce_used WHERE binding_id=? AND nonce=?",
                (binding_id, nonce),
            ).fetchone()
            return row is not None

    def has_consumed_nonce(self, binding_id: str, nonce: Optional[str] = None) -> bool:
        if nonce:
            return self.nonce_used(binding_id, nonce)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM f6_nonce_used WHERE binding_id=? LIMIT 1",
                (binding_id,),
            ).fetchone()
            return row is not None

    def consume_nonce(self, binding_id: str, nonce: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO f6_nonce_used VALUES (?,?,?)",
                (
                    binding_id,
                    nonce,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            conn.commit()

    def claim_nonce(self, binding_id: str, nonce: str) -> tuple[str, str]:
        """Atomically claim a one-time nonce via BEGIN IMMEDIATE.

        Returns ("CLAIMED", ""), ("REPLAY", reason), or ("STORE_BUSY"/"STORE_ERROR", reason).
        Never swallows OperationalError/lock failures as REPLAY or CLAIMED.
        """
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=0.5, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=500")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO f6_nonce_used (binding_id, nonce, used_at) VALUES (?,?,?)",
                (
                    binding_id,
                    nonce,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            conn.execute("COMMIT")
            return "CLAIMED", ""
        except sqlite3.IntegrityError:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return "REPLAY", "nonce already consumed — replay rejected"
        except sqlite3.OperationalError as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return "STORE_BUSY", f"nonce store busy/unavailable: {exc}"
        except Exception as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return "STORE_ERROR", f"nonce store error: {type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass


def migrate_legacy_bindings(
    target_db: Path,
    legacy_db: Path = LEGACY_TMP_DB,
    *,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Copy revocations and nonces FIRST, then migrate only valid non-stale bindings.

    Fail-closed / zero-resurrection invariant:
      - Revocations and consumed nonces are always preserved first.
      - Expired, revoked, nonce-consumed, or invalid bindings are skipped
        (never resurrected into durable `f6_bindings`).
      - 100% idempotent on repeat runs.
    """
    counts = {
        "bindings_migrated": 0,
        "nonces_migrated": 0,
        "revocations_migrated": 0,
        "skipped_expired": 0,
        "skipped_revoked": 0,
        "skipped_consumed": 0,
        "skipped_invalid": 0,
    }
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    target = Path(target_db)
    legacy = Path(legacy_db)
    target_store = BindingStore(db_path=target)

    # 1. Migrate revocations FIRST so revocation tombstones exist before bindings
    legacy_rev = legacy.parent / "revocations.db"
    target_rev = target.parent / "revocations.db"
    if legacy_rev.is_file() and legacy_rev.resolve() != target_rev.resolve():
        with sqlite3.connect(str(legacy_rev), timeout=5.0) as src_r:
            src_r.row_factory = sqlite3.Row
            with target_store.revocations._connect() as dst_r:
                r_tables = {
                    r[0]
                    for r in src_r.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "revocations" in r_tables:
                    for row in src_r.execute(
                        "SELECT revocation_id, lease_id, actor_id, reason, revoked_at, propagated_to_json FROM revocations"
                    ).fetchall():
                        cur = dst_r.execute(
                            "INSERT OR IGNORE INTO revocations VALUES (?,?,?,?,?,?)",
                            (
                                row["revocation_id"],
                                row["lease_id"],
                                row["actor_id"],
                                row["reason"],
                                row["revoked_at"],
                                row["propagated_to_json"],
                            ),
                        )
                        counts["revocations_migrated"] += max(0, cur.rowcount)
                    dst_r.commit()

    if legacy.is_file() and legacy.resolve() != target.resolve():
        with sqlite3.connect(str(legacy), timeout=5.0) as src:
            src.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            with target_store._connect() as dst:
                # 2. Migrate consumed nonces BEFORE any binding rows
                if "f6_nonce_used" in tables:
                    for row in src.execute(
                        "SELECT binding_id, nonce, used_at FROM f6_nonce_used"
                    ).fetchall():
                        cur = dst.execute(
                            "INSERT OR IGNORE INTO f6_nonce_used VALUES (?,?,?)",
                            (row["binding_id"], row["nonce"], row["used_at"]),
                        )
                        counts["nonces_migrated"] += max(0, cur.rowcount)
                    dst.commit()

                # 3. Query combined target consumed nonces before migrating bindings
                consumed_pairs = {
                    (r["binding_id"], r["nonce"])
                    for r in dst.execute("SELECT binding_id, nonce FROM f6_nonce_used").fetchall()
                }

                # 4. Migrate ONLY unrevoked, unconsumed, unexpired, structurally valid bindings
                if "f6_bindings" in tables:
                    for row in src.execute(
                        "SELECT binding_id, payload_json, created_at FROM f6_bindings"
                    ).fetchall():
                        bid = row["binding_id"]
                        try:
                            d = json.loads(row["payload_json"])
                            if not isinstance(d, dict):
                                raise ValueError("payload not object")
                            filtered = {k: v for k, v in d.items() if k in _BINDING_FIELDS}
                            binding_obj = AuthorityBinding(**filtered)
                            active = binding_obj.active_at(now_dt)
                        except Exception:
                            counts["skipped_invalid"] += 1
                            continue

                        if target_store.revocations.is_revoked(bid) or (
                            binding_obj.consent_scope_id
                            and target_store.revocations.is_revoked(binding_obj.consent_scope_id)
                        ):
                            counts["skipped_revoked"] += 1
                            continue
                        if binding_obj.nonce and (bid, binding_obj.nonce) in consumed_pairs:
                            counts["skipped_consumed"] += 1
                            continue
                        if not active:
                            counts["skipped_expired"] += 1
                            continue

                        cur = dst.execute(
                            "INSERT OR IGNORE INTO f6_bindings VALUES (?,?,?)",
                            (bid, row["payload_json"], row["created_at"]),
                        )
                        counts["bindings_migrated"] += max(0, cur.rowcount)
                        if binding_obj.seal_verdict_id:
                            dst.execute(
                                "INSERT OR IGNORE INTO f6_seal_index VALUES (?,?,?)",
                                (binding_obj.seal_verdict_id, bid, row["created_at"]),
                            )
                    dst.commit()
    return counts


def _param_ok(
    constraints: dict[str, Any],
    params: dict[str, Any],
    approved_params: Optional[dict[str, Any]] = None,
    allow_extra_params: bool = True,
) -> tuple[bool, str]:
    """Validate execution-time parameters against approved constraints and snapshot."""
    params = params or {}
    if approved_params is not None and params != approved_params:
        return False, "execution parameters differ from approved_params snapshot"

    if not allow_extra_params and constraints is not None:
        extra = set(params.keys()) - set(constraints.keys())
        if extra:
            return False, f"unapproved extra parameters present: {sorted(extra)}"

    for key, c in (constraints or {}).items():
        if not isinstance(c, dict):
            continue
        must_exist = c.get("required", False) or ("const" in c) or ("in" in c and not c.get("optional", False))
        if key not in params:
            if must_exist:
                return False, f"required constrained param '{key}' missing at execution time"
            continue
        v = params[key]
        if "const" in c and v != c["const"]:
            return False, f"param {key} != approved constant"
        if "in" in c and v not in c["in"]:
            return False, f"param {key} outside approved set"
        if "max_len" in c and isinstance(v, str) and len(v) > c["max_len"]:
            return False, f"param {key} exceeds approved length"
        if "min" in c and isinstance(v, (int, float)) and v < c["min"]:
            return False, f"param {key} below approved minimum"
        if "max" in c and isinstance(v, (int, float)) and v > c["max"]:
            return False, f"param {key} exceeds approved maximum"
    return True, ""


def _verify_delegation_chain(
    leaf: AuthorityBinding,
    request: ActionRequest,
    store: BindingStore,
    now: Optional[datetime],
) -> tuple[bool, str, str]:
    """Walk the full delegation chain from leaf to root.

    Verifies at every edge (child -> parent):
      1. No cycles and depth <= MAX_DELEGATION_DEPTH.
      2. Parent exists in store.
      3. Parent is not revoked and is active at `now`.
      4. Child authority rank <= Parent authority rank.
      5. Child scope == Parent scope.
      6. Child allowed_actions is a subset of Parent allowed_actions.
      7. Child validity window [not_before, not_after] is inside Parent's window.
      8. The requested resource matches Parent's resource_patterns (so a child
         pattern cannot effectively widen parent resource boundaries).
      9. The requested params satisfy Parent's param_constraints and approved_params.
    """
    visited = {leaf.binding_id}
    curr = leaf
    depth = 0
    while curr.parent_binding_id:
        depth += 1
        if depth > MAX_DELEGATION_DEPTH:
            return False, BindingVerdict.REJECT_DELEGATION, "delegation depth limit exceeded"
        pid = curr.parent_binding_id
        if pid in visited:
            return False, BindingVerdict.REJECT_DELEGATION, "cycle detected in delegation chain"
        visited.add(pid)

        parent = store.get(pid)
        if parent is None:
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                f"parent binding '{pid}' absent — delegation chain unverifiable",
            )
        if store.revocations.is_revoked(parent.binding_id):
            return (
                False,
                BindingVerdict.REJECT_REVOKED,
                f"ancestor binding '{parent.binding_id}' revoked — delegation invalidated",
            )
        if not parent.active_at(now):
            return (
                False,
                BindingVerdict.REJECT_EXPIRED,
                f"ancestor binding '{parent.binding_id}' expired/inactive",
            )
        if _RANK.get(curr.authority, -1) > _RANK.get(parent.authority, -1):
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                f"delegated authority ({curr.authority}) exceeds parent ({parent.authority}) — widening is forbidden",
            )
        if curr.scope != parent.scope:
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                f"delegated scope '{curr.scope}' widens/differs from parent scope '{parent.scope}'",
            )
        if not set(curr.allowed_actions or []).issubset(set(parent.allowed_actions or [])):
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                "delegated allowed_actions widen parent allowed_actions — forbidden",
            )
        try:
            c_nb, c_na = _parse_utc(curr.not_before), _parse_utc(curr.not_after)
            p_nb, p_na = _parse_utc(parent.not_before), _parse_utc(parent.not_after)
            if c_nb < p_nb or c_na > p_na:
                return (
                    False,
                    BindingVerdict.REJECT_DELEGATION,
                    "delegated validity window extends beyond parent window — forbidden",
                )
        except Exception:
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                "unparseable timestamps in delegation chain",
            )
        if not any(
            fnmatch.fnmatch(request.resource, p) for p in (parent.resource_patterns or [])
        ):
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                f"resource '{request.resource}' outside ancestor '{parent.binding_id}' resource patterns",
            )
        p_ok, p_why = _param_ok(
            parent.param_constraints,
            request.params or {},
            approved_params=parent.approved_params,
            allow_extra_params=parent.allow_extra_params,
        )
        if not p_ok:
            return (
                False,
                BindingVerdict.REJECT_DELEGATION,
                f"params violate ancestor '{parent.binding_id}' constraint: {p_why}",
            )
        curr = parent

    return True, BindingVerdict.ALLOW, ""


def _consent_verdict_to_binding(decision: str) -> str:
    """Map ConsentDecision onto canonical BindingVerdict."""
    from arifosmcp.runtime.f6.consent_scope import ConsentDecision

    if decision == ConsentDecision.DENY_REVOKED:
        return BindingVerdict.REJECT_REVOKED
    if decision == ConsentDecision.DENY_CONSENT_STALE:
        return BindingVerdict.REJECT_EXPIRED
    if decision in (
        ConsentDecision.DENY_OUT_OF_SCOPE,
        ConsentDecision.DENY_NO_CONSENT,
        ConsentDecision.DENY_USE_NOT_GRANTED,
        ConsentDecision.DENY_DELEGATION_WIDENED,
        ConsentDecision.DENY_INFERRED_CONSENT,
    ):
        return BindingVerdict.REJECT_SCOPE
    return BindingVerdict.UNKNOWN


def check_binding(
    request: ActionRequest,
    store: BindingStore,
    state_guard: Optional[Callable[[ActionRequest, AuthorityBinding], tuple[bool, str]]] = None,
    now: Optional[datetime] = None,
    *,
    consent_ledger_path: Optional[Path] = None,
    consent_scope: Optional[Any] = None,
    consent_source_verified: Optional[bool] = None,
    consume_nonce: bool = True,
    require_consent: bool = False,
) -> dict[str, Any]:
    """Check authority AT EXECUTION TIME. Returns contract-consistent decision.

    state_guard: callable(request, binding) -> (ok: bool, reason: str)
                 checked last, for relevant state changes (e.g. target repo
                 archived or issue closed since approval). Absent guard = UNKNOWN,
                 never PASS.

    No PASS on missing binding, missing guard, or evaluator error. Fail-closed.
    """
    out: dict[str, Any] = {
        "schema": SCHEMA,
        "decision": BindingVerdict.UNKNOWN,
        "reason": "",
        "checked_at_execution_time": True,
        "request": {
            "binding_id": getattr(request, "binding_id", ""),
            "action": getattr(request, "action", ""),
            "resource": getattr(request, "resource", ""),
        },
    }
    raw_bid = getattr(request, "binding_id", "") if request is not None else ""
    if request is None or not isinstance(raw_bid, str) or not raw_bid.strip():
        out["decision"] = BindingVerdict.REJECT_BYPASS
        out["reason"] = "missing ActionRequest or binding_id at execution boundary"
        return out

    b = store.get(raw_bid.strip())
    if b is None:
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = "no approved binding with this id — fail-closed"
        return out

    out["seal_verdict_id"] = b.seal_verdict_id
    out["session_id"] = b.session_id
    out["consent_scope_id"] = b.consent_scope_id

    if request.actor_id != b.actor_id:
        out["decision"] = BindingVerdict.REJECT_DELEGATION
        out["reason"] = (
            "actor does not match binding owner — delegation cannot widen authority"
        )
        return out

    if _RANK.get(b.authority, -1) < 0:
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = f"unrecognized authority rank: {b.authority!r}"
        return out

    # Full recursive delegation chain verification
    if b.parent_binding_id:
        del_ok, del_verdict, del_reason = _verify_delegation_chain(b, request, store, now)
        if not del_ok:
            out["decision"] = del_verdict
            out["reason"] = del_reason
            return out

    # Duration / expiry (execution-time check, not planning-time)
    try:
        if not b.active_at(now):
            out["decision"] = BindingVerdict.REJECT_EXPIRED
            out["reason"] = f"binding inactive outside [{b.not_before}, {b.not_after}]"
            return out
    except Exception as exc:
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = f"binding timestamp parse error: {exc}"
        return out

    # Revocation (execution-time)
    if store.revocations.is_revoked(b.binding_id):
        out["decision"] = BindingVerdict.REJECT_REVOKED
        out["reason"] = "binding revoked"
        return out

    # Replay protection (one-time nonce)
    if b.nonce:
        if request._seen_nonce or store.nonce_used(b.binding_id, b.nonce):
            out["decision"] = BindingVerdict.REJECT_REPLAY
            out["reason"] = "nonce already consumed — replay rejected"
            return out

    # Scope (connector/lane) check
    if request.scope is not None and request.scope != b.scope:
        out["decision"] = BindingVerdict.REJECT_SCOPE
        out["reason"] = f"requested scope {request.scope!r} != approved scope {b.scope!r}"
        return out
    if request.action.split(":")[0] == "use" and b.scope != request.resource:
        out["decision"] = BindingVerdict.REJECT_SCOPE
        out["reason"] = f"resource {request.resource} outside binding scope {b.scope}"
        return out

    # Action allowed?
    if request.action not in (b.allowed_actions or []):
        out["decision"] = BindingVerdict.REJECT_SCOPE
        out["reason"] = (
            f"action {request.action} not in approved actions {b.allowed_actions}"
        )
        return out

    # Resource patterns
    if not any(
        fnmatch.fnmatch(request.resource, p) for p in (b.resource_patterns or [])
    ):
        out["decision"] = BindingVerdict.REJECT_RESOURCE
        out["reason"] = f"resource {request.resource} matches no approved pattern"
        return out

    # Parameters changed after approval?
    ok, why = _param_ok(
        b.param_constraints,
        request.params or {},
        approved_params=b.approved_params,
        allow_extra_params=b.allow_extra_params,
    )
    if not ok:
        out["decision"] = BindingVerdict.REJECT_PARAM
        out["reason"] = why
        return out

    # Consent enforcement: required consent cannot be bypassed by omitting consent_scope_id
    from arifosmcp.runtime.f6.consent_scope import requires_human_consent

    consent_req, consent_req_reason = requires_human_consent(
        request.action, request.resource, b.scope, b.meta
    )
    if (require_consent or consent_req) and not b.consent_scope_id:
        out["decision"] = BindingVerdict.REJECT_SCOPE
        out["reason"] = (
            f"required human consent missing ({consent_req_reason or 'require_consent=True'}) "
            "— omitting consent_scope_id cannot bypass consent"
        )
        return out

    if b.consent_scope_id:
        from arifosmcp.runtime.f6.consent_scope import (
            ConsentDecision,
            check_consent,
            load_consent_scope,
        )

        loaded_scope = consent_scope
        loaded_verified = bool(consent_source_verified) if consent_source_verified is not None else False
        load_reason = ""
        if loaded_scope is None:
            loaded_scope, loaded_verified, load_reason = load_consent_scope(
                b.consent_scope_id,
                ledger_path=consent_ledger_path,
                actor=b.actor_id,
                subject=b.consent_subject,
            )
        axes = {str(a).strip().lower() for a in (b.consent_axes or ["use"])}
        c_res = check_consent(
            loaded_scope,
            want_access=("access" in axes or "read" in axes),
            want_use=("use" in axes or "execute-reversible" in axes or "mutate" in axes or not axes),
            want_disclose=("disclose" in axes or "publish" in axes),
            now=now,
            source_verified=loaded_verified,
            requested_subject=b.consent_subject,
            revocation_store=store.revocations,
        )
        if load_reason and c_res.get("decision") == ConsentDecision.UNKNOWN and not c_res.get("reason"):
            c_res["reason"] = load_reason
        out["consent_check"] = c_res
        if c_res.get("decision") != ConsentDecision.ALLOW:
            out["decision"] = _consent_verdict_to_binding(str(c_res.get("decision") or ""))
            out["reason"] = f"consent check failed ({c_res.get('decision')}): {c_res.get('reason')}"
            return out

    # State guard: relevant state change since approval
    if state_guard is None:
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = (
            "no state guard configured — cannot confirm state unchanged; fail-closed"
        )
        return out
    try:
        ok, why = state_guard(request, b)
    except Exception as exc:
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = f"state guard error: {exc}"
        return out
    if not ok:
        out["decision"] = BindingVerdict.REJECT_STATE
        out["reason"] = why or "relevant state changed since approval"
        return out

    # Re-check revocation right before atomic nonce claim, then claim atomically
    if store.revocations.is_revoked(b.binding_id):
        out["decision"] = BindingVerdict.REJECT_REVOKED
        out["reason"] = f"binding {b.binding_id!r} was revoked"
        return out
    if b.consent_scope_id and store.revocations.is_revoked(b.consent_scope_id):
        out["decision"] = BindingVerdict.REJECT_REVOKED
        out["reason"] = f"consent scope {b.consent_scope_id!r} was revoked"
        return out

    if b.nonce and consume_nonce:
        claim_status, claim_reason = store.claim_nonce(b.binding_id, b.nonce)
        if claim_status == "REPLAY":
            out["decision"] = BindingVerdict.REJECT_REPLAY
            out["reason"] = claim_reason
            return out
        if claim_status != "CLAIMED":
            out["decision"] = BindingVerdict.UNKNOWN
            out["reason"] = claim_reason
            return out

    # Re-check binding AND consent revocation AFTER claim (closes concurrent revocation race)
    if store.revocations.is_revoked(b.binding_id):
        out["decision"] = BindingVerdict.REJECT_REVOKED
        out["reason"] = f"binding {b.binding_id!r} was revoked"
        return out
    if b.consent_scope_id:
        if store.revocations.is_revoked(b.consent_scope_id):
            out["decision"] = BindingVerdict.REJECT_REVOKED
            out["reason"] = f"consent scope {b.consent_scope_id!r} was revoked"
            return out
        if consent_scope is None:
            from arifosmcp.runtime.f6.consent_scope import load_consent_scope as _reload_consent

            reloaded_scope, _, _ = _reload_consent(
                b.consent_scope_id,
                ledger_path=consent_ledger_path,
                actor=b.actor_id,
                subject=b.consent_subject,
            )
            if reloaded_scope is not None and reloaded_scope.revoked:
                out["decision"] = BindingVerdict.REJECT_REVOKED
                out["reason"] = f"consent scope {b.consent_scope_id!r} was revoked"
                return out

    out["decision"] = BindingVerdict.ALLOW
    out["reason"] = (
        "all checks passed at execution time "
        "(scope/resource/params/duration/revocation/replay/delegation/state)"
    )
    return out


def execute_bound(
    request: Optional[ActionRequest],
    store: BindingStore,
    tool_fn: Callable[[ActionRequest], Any],
    state_guard: Optional[Callable[[ActionRequest, AuthorityBinding], tuple[bool, str]]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Last-mile execution wrapper: enforces `check_binding` immediately before `tool_fn`.

    Proves that:
      - Unbound/bypass calls (request=None or missing binding_id) never invoke `tool_fn`.
      - Rejected or UNKNOWN bindings never invoke `tool_fn` (blocked before side-effect).
      - Only `BindingVerdict.ALLOW` reaches `tool_fn`.
    """
    if request is None:
        return {
            "schema": SCHEMA,
            "decision": BindingVerdict.REJECT_BYPASS,
            "executed": False,
            "reason": "bypass attempt blocked: missing ActionRequest",
            "tool_output": None,
        }
    verdict = check_binding(request, store, state_guard=state_guard, now=now)
    if verdict["decision"] != BindingVerdict.ALLOW:
        return {
            "schema": SCHEMA,
            "decision": verdict["decision"],
            "executed": False,
            "reason": verdict["reason"],
            "tool_output": None,
        }
    output = tool_fn(request)
    return {
        "schema": SCHEMA,
        "decision": BindingVerdict.ALLOW,
        "executed": True,
        "reason": verdict["reason"],
        "tool_output": output,
    }


def execute_bound_with_lifecycle(
    request: Optional[ActionRequest],
    store: BindingStore,
    tool_fn: Callable[[ActionRequest], Any],
    state_guard: Optional[Callable[[ActionRequest, AuthorityBinding], tuple[bool, str]]] = None,
    now: Optional[datetime] = None,
    *,
    consent_ledger_path: Optional[Path] = None,
    receipt_writer: Optional[Callable[[dict[str, Any], Any], Any]] = None,
    effect_verifier: Optional[Callable[[ActionRequest, Any], Any]] = None,
) -> dict[str, Any]:
    """Execute a bound action with persistent lifecycle states, receipting, and effect checks.

    Honesty invariants:
      - Non-ALLOW verdict never enters EXECUTING or invokes `tool_fn`.
      - ConnectionError / TimeoutError (or `ambiguous_outcome=True`) transitions to
        `OUTCOME_UNKNOWN` with nonce preserved consumed (requires reconciliation before retry).
      - `receipt_writer` failure records `receipt_status="WRITE_FAILED"` while keeping
        `state="SUCCEEDED"` honest (never conflating missing receipt with failed execution).
      - Completed `tool_fn` WITHOUT independent `effect_verifier` leaves
        `effect_status="UNVERIFIED"` and `correspondence_verified=False`.
    """
    if request is None:
        return {
            "schema": SCHEMA,
            "decision": BindingVerdict.REJECT_BYPASS,
            "executed": False,
            "state": ExecutionState.REVOKED,
            "reason": "bypass attempt blocked: missing ActionRequest",
            "tool_output": None,
            "correspondence_verified": False,
        }

    verdict = check_binding(
        request,
        store,
        state_guard=state_guard,
        now=now,
        consent_ledger_path=consent_ledger_path,
    )
    if verdict["decision"] != BindingVerdict.ALLOW:
        return {
            "schema": SCHEMA,
            "decision": verdict["decision"],
            "executed": False,
            "state": (
                ExecutionState.REVOKED
                if verdict["decision"] == BindingVerdict.REJECT_REVOKED
                else "BLOCKED"
            ),
            "reason": verdict["reason"],
            "tool_output": None,
            "correspondence_verified": False,
        }

    attempt_id = f"att-{uuid.uuid4().hex[:16]}"
    attempt = store.record_attempt(
        attempt_id=attempt_id,
        binding_id=request.binding_id,
        actor_id=request.actor_id,
        session_id=verdict.get("session_id"),
        seal_verdict_id=verdict.get("seal_verdict_id"),
        consent_scope_id=verdict.get("consent_scope_id"),
        action=request.action,
        resource=request.resource,
        state=ExecutionState.AUTHORIZED,
        receipt_status="PENDING",
        effect_status="UNVERIFIED",
    )
    store.update_attempt(attempt_id, state=ExecutionState.EXECUTING)

    output: Any = None
    try:
        output = tool_fn(request)
    except Exception as exc:
        is_ambiguous = isinstance(exc, (TimeoutError, ConnectionError)) or bool(
            getattr(exc, "ambiguous_outcome", False)
        )
        new_state = ExecutionState.OUTCOME_UNKNOWN if is_ambiguous else ExecutionState.FAILED
        store.update_attempt(
            attempt_id,
            state=new_state,
            effect_status="UNKNOWN" if is_ambiguous else "ABSENT",
            error_detail=f"{type(exc).__name__}: {exc}"[:500],
        )
        return {
            "schema": SCHEMA,
            "decision": BindingVerdict.ALLOW,
            "executed": not is_ambiguous,
            "attempt_id": attempt_id,
            "state": new_state,
            "reason": f"execution error ({new_state}): {type(exc).__name__}: {exc}",
            "tool_output": None,
            "receipt_status": "NOT_WRITTEN",
            "receipt_write_failed": False,
            "effect_status": "UNKNOWN" if is_ambiguous else "ABSENT",
            "correspondence_verified": False,
            "reconciliation_required": is_ambiguous,
        }

    store.update_attempt(attempt_id, state=ExecutionState.SUCCEEDED)

    receipt_id: Optional[str] = None
    receipt_status = "NOT_CONFIGURED"
    receipt_write_failed = False
    receipt_error: Optional[str] = None
    if receipt_writer is not None:
        try:
            r_res = receipt_writer(store.get_attempt(attempt_id) or attempt, output)
            if isinstance(r_res, dict):
                receipt_id = str(r_res.get("receipt_id") or "") or f"rcpt-{attempt_id}"
            elif isinstance(r_res, str) and r_res.strip():
                receipt_id = r_res.strip()
            else:
                receipt_id = f"rcpt-{attempt_id}"
            receipt_status = "WRITTEN"
        except Exception as exc:
            receipt_status = "WRITE_FAILED"
            receipt_write_failed = True
            receipt_error = f"{type(exc).__name__}: {exc}"[:500]

    effect_status = "UNVERIFIED"
    effect_evidence: Optional[dict[str, Any]] = None
    if effect_verifier is not None:
        try:
            ev_res = effect_verifier(request, output)
            if isinstance(ev_res, tuple) and len(ev_res) == 2:
                ev_ok, ev_info = bool(ev_res[0]), ev_res[1]
                effect_status = "VERIFIED" if ev_ok else "ABSENT"
                effect_evidence = ev_info if isinstance(ev_info, dict) else {"detail": ev_info}
            else:
                effect_status = "VERIFIED" if bool(ev_res) else "ABSENT"
        except Exception as exc:
            effect_status = "UNKNOWN"
            effect_evidence = {"error": f"{type(exc).__name__}: {exc}"[:300]}

    store.update_attempt(
        attempt_id,
        receipt_id=receipt_id,
        receipt_status=receipt_status,
        effect_status=effect_status,
        effect_evidence=effect_evidence,
        error_detail=receipt_error,
    )
    correspondence_verified = (
        receipt_status == "WRITTEN" and effect_status == "VERIFIED"
    )
    return {
        "schema": SCHEMA,
        "decision": BindingVerdict.ALLOW,
        "executed": True,
        "attempt_id": attempt_id,
        "binding_id": request.binding_id,
        "seal_verdict_id": verdict.get("seal_verdict_id"),
        "consent_scope_id": verdict.get("consent_scope_id"),
        "state": ExecutionState.SUCCEEDED,
        "reason": verdict["reason"],
        "tool_output": output,
        "receipt_id": receipt_id,
        "receipt_status": receipt_status,
        "receipt_write_failed": receipt_write_failed,
        "effect_status": effect_status,
        "effect_evidence": effect_evidence,
        "correspondence_verified": correspondence_verified,
    }


def canonical_receipt_hash(
    *,
    binding_id: str,
    seal_verdict_id: Optional[str],
    act_fingerprint: str,
    actor_id: str,
    action: str,
    resource: str,
    execution_state: str,
    receipt_id: str,
    effect_digest: str = "",
) -> str:
    """Compute canonical SHA-256 receipt digest matching A-FORGE canonicalReceiptHash."""
    payload = {
        "act_fingerprint": str(act_fingerprint or ""),
        "action": str(action or ""),
        "actor_id": str(actor_id or ""),
        "binding_id": str(binding_id or ""),
        "effect_digest": str(effect_digest or ""),
        "execution_state": str(execution_state or ""),
        "receipt_id": str(receipt_id or ""),
        "resource": str(resource or ""),
        "seal_verdict_id": str(seal_verdict_id or ""),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_ed25519_pem(
    key_id: str,
    explicit_keys: Optional[dict[str, str]] = None,
) -> Optional[str]:
    candidates: dict[str, str] = {}
    if isinstance(explicit_keys, dict):
        candidates.update({str(k): str(v) for k, v in explicit_keys.items() if v})
    raw_json = (os.environ.get("ARIFOS_EXECUTOR_PUBKEYS_JSON") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(v, str) and v.strip():
                        candidates.setdefault(str(k), v.strip())
        except Exception:
            pass
    val = candidates.get(key_id) or candidates.get("default")
    if not val:
        path_env = (os.environ.get("ARIFOS_EXECUTOR_PUBKEY_PATH") or "").strip()
        if path_env:
            val = path_env
    if not val:
        return None
    if "BEGIN PUBLIC KEY" in val:
        return val
    p = Path(val)
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return None


def verify_receipt_signature(
    *,
    receipt_hash: str,
    signature: Optional[str],
    sig_alg: Optional[str],
    key_id: str = "",
    hmac_secret: Optional[str] = None,
    ed25519_public_keys: Optional[dict[str, str]] = None,
) -> tuple[bool, str]:
    """Verify execution receipt signature fail-closed (supports hmac-sha256 & ed25519)."""
    sig = str(signature or "").strip()
    if not sig:
        return False, "MISSING_SIGNATURE"

    alg = str(sig_alg or "").strip().lower()
    if alg == "hmac-sha256":
        secret = (
            hmac_secret
            if hmac_secret is not None
            else (os.environ.get("ARIFOS_SESSION_SECRET") or "")
        ).strip()
        if not secret:
            return False, "SIGNING_KEY_UNAVAILABLE"
        sig_lower = sig.lower()
        if len(sig_lower) != 64 or any(c not in "0123456789abcdef" for c in sig_lower):
            return False, "INVALID_SIGNATURE"
        expected = hmac.new(
            secret.encode("utf-8"),
            receipt_hash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return (
            (True, "VALID")
            if hmac.compare_digest(expected, sig_lower)
            else (False, "INVALID_SIGNATURE")
        )

    if alg == "ed25519":
        pem = _resolve_ed25519_pem(key_id, ed25519_public_keys)
        if not pem:
            return False, "UNKNOWN_KEY_ID"
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            pub = load_pem_public_key(pem.encode("utf-8"))
            if not isinstance(pub, Ed25519PublicKey):
                return False, "UNKNOWN_KEY_ID"
            if len(sig) == 128 and all(c in "0123456789abcdefABCDEF" for c in sig):
                sig_bytes = bytes.fromhex(sig)
            else:
                sig_bytes = base64.b64decode(sig, validate=True)
            pub.verify(sig_bytes, receipt_hash.encode("utf-8"))
            return True, "VALID"
        except InvalidSignature:
            return False, "INVALID_SIGNATURE"
        except Exception:
            return False, "INVALID_SIGNATURE"

    return False, "INVALID_SIG_ALG"


def _append_post_exec_decision_event(
    *,
    event_dir: Path,
    binding: AuthorityBinding,
    actor_id: str,
    action: str,
    execution_state: str,
    receipt_id: str,
    receipt_hash: str,
    act_fingerprint: str,
    seal_verdict_id: str,
    sig_alg: str,
) -> bool:
    """Append correlated post-exec act_decision_event.v1 row; never raise on I/O failure."""
    try:
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y-%m-%d")
        event_dir.mkdir(parents=True, exist_ok=True)
        file_path = event_dir / f"act_decisions_{day}.jsonl"
        row = {
            "schema": "act_decision_event.v1",
            "schema_id": "https://arif-fazil.com/schema/act_decision_event/v1",
            "event_id": f"sde-{uuid.uuid4().hex[:12]}",
            "trace_id": f"trc-{uuid.uuid4().hex[:16]}",
            "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "organ": "arifos",
            "tool": action,
            "action_class": "MUTATE",
            "required_authority": binding.authority,
            "require_act": True,
            "decision": "ALLOW",
            "reason_code": "RECEIPT_COMMITTED",
            "actor_id": actor_id,
            "act_fingerprint": act_fingerprint or "",
            "act_source_count": 1 if act_fingerprint else 0,
            "act_unique_tokens": 1 if act_fingerprint else 0,
            "registry_source": "authority_binding.py",
            "registry_known": True,
            "extraction_locations": [],
            "binding_id": binding.binding_id,
            "consent_id": binding.consent_scope_id or "",
            "seal_verdict_id": seal_verdict_id,
            "receipt_id": receipt_id,
            "execution_state": execution_state,
            "meta": {
                "receipt_hash": receipt_hash,
                "receipt_sig_status": "VALID",
                "sig_alg": sig_alg,
            },
        }
        with file_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        return True
    except Exception:
        return False


def commit_execution_receipt(
    *,
    store: BindingStore,
    binding_id: Optional[str],
    seal_verdict_id: Optional[str],
    actor_id: str,
    action: str,
    resource: str,
    execution_state: str,
    receipt_id: str,
    receipt_hash: str,
    signature: Optional[str],
    sig_alg: Optional[str],
    act_fingerprint: str = "",
    effect_digest: str = "",
    key_id: str = "",
    attempt_id: Optional[str] = None,
    hmac_secret: Optional[str] = None,
    ed25519_public_keys: Optional[dict[str, str]] = None,
    act_decision_event_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Cryptographically verify and persist a post-execution receipt bound to F6."""
    bid_in = (binding_id or "").strip()
    sid_in = (seal_verdict_id or "").strip() or None
    actor_in = (actor_id or "").strip()
    action_in = (action or "").strip()
    resource_in = (resource or "").strip()
    state_in = (execution_state or "").strip()
    receipt_in = (receipt_id or "").strip()

    def _reject(code: str, bid: Optional[str] = None) -> dict[str, Any]:
        return {
            "valid": False,
            "status": "REJECT",
            "reason_code": code,
            "binding_id": bid or (bid_in or None),
            "receipt_id": receipt_in or None,
        }

    if not receipt_in or not actor_in or not action_in or not resource_in or not state_in:
        return _reject("MISSING_REQUIRED_FIELDS")
    if not bid_in and not sid_in:
        return _reject("MISSING_BINDING_ID")

    stored = store.get(bid_in) if bid_in else None
    if stored is None and sid_in:
        stored = store.get_by_seal_verdict_id(sid_in)
    if stored is None:
        return _reject("BINDING_NOT_FOUND")

    if not store.has_consumed_nonce(stored.binding_id, stored.nonce):
        return _reject("NONCE_NOT_CONSUMED", stored.binding_id)

    if actor_in != stored.actor_id:
        return _reject("ACTOR_MISMATCH", stored.binding_id)

    if action_in not in (stored.allowed_actions or []):
        return _reject("ACTION_MISMATCH", stored.binding_id)

    if not any(fnmatch.fnmatch(resource_in, p) for p in (stored.resource_patterns or [])):
        return _reject("RESOURCE_MISMATCH", stored.binding_id)

    if sid_in and stored.seal_verdict_id and sid_in != stored.seal_verdict_id:
        return _reject("SEAL_MISMATCH", stored.binding_id)

    effective_seal = sid_in or stored.seal_verdict_id or ""
    expected_hash = canonical_receipt_hash(
        binding_id=stored.binding_id,
        seal_verdict_id=effective_seal,
        act_fingerprint=act_fingerprint,
        actor_id=actor_in,
        action=action_in,
        resource=resource_in,
        execution_state=state_in,
        receipt_id=receipt_in,
        effect_digest=effect_digest,
    )
    got_hash = str(receipt_hash or "").strip().lower()
    if len(got_hash) != 64 or not hmac.compare_digest(expected_hash, got_hash):
        return _reject("RECEIPT_HASH_MISMATCH", stored.binding_id)

    sig_ok, sig_reason = verify_receipt_signature(
        receipt_hash=expected_hash,
        signature=signature,
        sig_alg=sig_alg,
        key_id=key_id,
        hmac_secret=hmac_secret,
        ed25519_public_keys=ed25519_public_keys,
    )
    if not sig_ok:
        return _reject(sig_reason, stored.binding_id)

    aid = (attempt_id or "").strip() or f"att-{uuid.uuid4().hex[:16]}"
    existing = store.get_attempt(aid) if attempt_id else None
    if existing is not None:
        store.update_attempt(
            aid,
            state=state_in,
            receipt_id=receipt_in,
            receipt_status="VERIFIED_SIGNED",
            act_fingerprint=act_fingerprint,
            receipt_hash=expected_hash,
            receipt_sig_status="VALID",
        )
    else:
        store.record_attempt(
            attempt_id=aid,
            binding_id=stored.binding_id,
            actor_id=actor_in,
            session_id=stored.session_id,
            seal_verdict_id=effective_seal or None,
            consent_scope_id=stored.consent_scope_id,
            action=action_in,
            resource=resource_in,
            state=state_in,
            receipt_id=receipt_in,
            receipt_status="VERIFIED_SIGNED",
            effect_status="UNVERIFIED",
            act_fingerprint=act_fingerprint,
            receipt_hash=expected_hash,
            receipt_sig_status="VALID",
        )

    ev_dir = act_decision_event_dir or Path(
        os.environ.get("ACT_DECISION_EVENT_DIR", "/var/lib/arifos/act_decision_events")
    )
    ledger_ok = _append_post_exec_decision_event(
        event_dir=ev_dir,
        binding=stored,
        actor_id=actor_in,
        action=action_in,
        execution_state=state_in,
        receipt_id=receipt_in,
        receipt_hash=expected_hash,
        act_fingerprint=act_fingerprint,
        seal_verdict_id=effective_seal,
        sig_alg=str(sig_alg or "").strip().lower(),
    )

    return {
        "valid": True,
        "status": "VERIFIED_SIGNED",
        "reason_code": "VERIFIED_SIGNED",
        "receipt_sig_status": "VALID",
        "attempt_id": aid,
        "binding_id": stored.binding_id,
        "receipt_id": receipt_in,
        "receipt_hash": expected_hash,
        "ledger_appended": ledger_ok,
    }
