#!/usr/bin/env python3
"""f6_witness_review.py — the human-witness lane for F6 MARUAH meters.

WHY (F6 spec §5d + F6_MARUAH_CANON.md):
  The F6 producer requires witness == REVIEWED (a qualified human acceptance of
  the meter report within 7 days). Silence is never a pass: an empty, stale,
  rejected, deferred, unauthenticated, or test row keeps F6 honestly
  UNWITNESSED/STALE. This CLI is the SANCTIONED PATH for that human act — it
  renders the current meter report for review and, ONLY on explicit human
  confirmation with the human's own statement, appends a witness row.

CONTRACT
  render (default)   : print the six meters + report sha256 + witness status.
                       Writes NOTHING (unless --freeze-to <path> is given).
  --interactive / -i : zero-flag/zero-quote live TTY flow: freezes the report
                       once, displays the six meters + hash, reads the human's
                       own words from stdin, binds that exact frozen hash, and
                       records executor metadata separately from actor_id.
  --confirm          : append a witness row. REQUIRES --statement "<the
                       human's own words>" (non-empty). Refuses without it.
                       The statement is recorded verbatim — the tool never
                       composes, completes, or paraphrases it.

  No pipeline, cron, or agent may invoke --confirm on a human's behalf:
  fabricating a witness row is exactly the ceremony-masquerading-as-gate
  failure class F6 exists to prevent. When an agent harness environment or
  agent executor is detected, --confirm refuses (rc 2, writes nothing) and
  build_witness_row never sets human_witness=True.

HARDENING (2026-12-29, FI-002 follow-up):
  1. `_witness_status` in `arifosmcp/runtime/f6/meters.py` fails closed with NO
     "if present" skips on mandatory fields: test=False, human_witness=True,
     decision=ACCEPT, act_type=acceptance, actor_id, statement, verified
     actor_authentication (method + verification_status + evidence + matching
     verified_claims), equal 64-hex subject/outcome/report hashes, non-agent
     executed_by, valid source_record_hash, non-future timestamp within 7d,
     and unexpired expires_at (when set).
  2. Frozen report snapshot (`--freeze-to` / `--report-file`) and single-eval
     report binding guarantee `subject_hash == outcome_witness_hash ==
     report_sha256`. Mismatched hashes fail closed even without
     --bind-report-as-outcome.
  3. `executed_by` records the command executor separately from `actor_id`.
     Agent execution refuses --confirm and never qualifies.
  4. `auth_evidence` is verified against real session records (owner must match
     --actor), Ed25519 ACT tokens (claims.actor must match --actor), or a live
     interactive TTY — free text is rejected.
  5. `--interactive` / `scripts/f6_witness.py`: show table, type statement,
     press Enter. No flags, no quotes.

KNOWN LIMITATIONS:
  Field checks, source_record_hash, and env-based agent detection cannot stop a
  root-privileged local adversary who edits human_witness.jsonl directly, strips
  agent environment variables, or creates a synthetic PTY. Strong tamper-proof
  human witnessing requires an out-of-server signing key held off the VPS (see
  docs/security/F6_WITNESS_EXTERNAL_SIGNING_DESIGN.md — design only, not built).

TEST SEAM:
  ARIFOS_HUMAN_WITNESS     overrides the ledger path (tests only).
  ARIFOS_SESSION_DIRS      colon-separated dirs scanned for *-session.json.
  ARIFOS_RUNTIME_SESSIONS  overrides /var/lib/arifos/runtime_sessions.json.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Worktree-safe import: ensure the repo root containing this script takes precedence.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if (_REPO_ROOT / "arifosmcp").is_dir():
    _root_str = str(_REPO_ROOT)
    if not sys.path or sys.path[0] != _root_str:
        if _root_str in sys.path:
            sys.path.remove(_root_str)
        sys.path.insert(0, _root_str)

WITNESS_PATH = Path("/var/lib/arifos/human_witness.jsonl")
DEFAULT_SESSION_DIRS = (Path("/run/arifos"),)
DEFAULT_RUNTIME_SESSIONS_PATH = Path("/var/lib/arifos/runtime_sessions.json")

SCHEMA_VERSION = "human_witness.v2"
SNAPSHOT_SCHEMA_VERSION = "f6_report_snapshot.v1"

ACT_TYPES = ("authorization", "acceptance", "rejection", "deferral", "statement")
POSITIVE_ACT_TYPES = ("authorization", "acceptance")
DECISION_BY_ACT = {
    "authorization": "AUTHORIZE",
    "acceptance": "ACCEPT",
    "rejection": "REJECT",
    "deferral": "DEFER",
    "statement": "NOTE",
}

AUTHENTICATED_METHODS = ("authenticated_signed", "authenticated_session", "authenticated_tty")
DEFAULT_AUTH_METHOD = "unauthenticated_local_cli"
AUTH_METHODS = (DEFAULT_AUTH_METHOD,) + AUTHENTICATED_METHODS

_SESSION_ID_RE = re.compile(r"\b(SEAL-[0-9a-fA-F]{8,32}|sid_sess-[0-9a-zA-Z_-]{6,64})\b")
_ACT_V2_RE = re.compile(r"\b(act_v2\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_AGENT_ENV_MARKERS: tuple[tuple[str, str], ...] = (
    ("CLAUDECODE", "claude-code"),
    ("CLAUDE_CODE", "claude-code"),
    ("CODEX_CI", "codex"),
    ("CODEX_SESSION", "codex"),
    ("OPENCODE", "opencode"),
    ("OPENCODE_SESSION", "opencode"),
    ("HERMES_SESSION", "hermes"),
    ("AGY_SESSION_ID", "agy"),
    ("ANTIGRAVITY_CLI", "agy"),
    ("GEMINI_CLI", "gemini-cli"),
)


class WitnessBindingError(ValueError):
    """Raised when a row cannot be written with truthful bindings."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_iso_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _canonical_report_sha256(report: dict) -> str:
    canonical = json.dumps(report, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_report() -> dict:
    """Evaluate the six meters (read-only) and fingerprint the report."""
    from arifosmcp.runtime.f6.meters import evaluate_all

    report = evaluate_all()
    return {
        "report": report,
        "report_sha256": _canonical_report_sha256(report),
    }


def write_report_snapshot(bundle: dict, snapshot_path: Path) -> Path:
    """Write a frozen F6 report snapshot JSON to snapshot_path."""
    report = bundle.get("report")
    if not isinstance(report, dict):
        raise WitnessBindingError("INVALID_REPORT_BUNDLE")
    digest = _canonical_report_sha256(report)
    payload = {
        "schema": SNAPSHOT_SCHEMA_VERSION,
        "frozen_at": _now_iso(),
        "report_sha256": digest,
        "report": report,
    }
    snapshot_path = Path(snapshot_path)
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return snapshot_path


def load_report_snapshot(snapshot_path: Path) -> dict:
    """Load and verify a frozen F6 report snapshot JSON."""
    path = Path(snapshot_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WitnessBindingError(f"FROZEN_REPORT_UNREADABLE: {exc}") from exc
    if not isinstance(raw, dict):
        raise WitnessBindingError("FROZEN_REPORT_INVALID: root must be a JSON object")
    report = raw.get("report")
    claimed = str(raw.get("report_sha256") or "").strip().lower()
    if not isinstance(report, dict) or not claimed:
        raise WitnessBindingError("FROZEN_REPORT_INVALID: missing report or report_sha256")
    actual = _canonical_report_sha256(report)
    if actual.lower() != claimed:
        raise WitnessBindingError(
            f"FROZEN_REPORT_HASH_MISMATCH: claimed={claimed} actual={actual}"
        )
    return {
        "report": report,
        "report_sha256": actual,
        "snapshot_path": str(path),
    }


def _detect_agent_harness_env(env: Mapping[str, str] | None = None) -> str | None:
    environ = os.environ if env is None else env
    explicit_harness = str(environ.get("ARIFOS_AGENT_HARNESS") or "").strip()
    if explicit_harness:
        return explicit_harness
    explicit_actor = str(environ.get("ARIFOS_ACTOR_ID") or "").strip()
    if explicit_actor:
        return explicit_actor
    for key, label in _AGENT_ENV_MARKERS:
        if str(environ.get(key) or "").strip():
            return label
    return None


def detect_executor(
    cli_executed_by: str | None = None,
    *,
    stdin: Any = None,
    stdout: Any = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Identify the process/user executing this CLI separately from witness actor_id."""
    environ = os.environ if env is None else env
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    try:
        os_user = getpass.getuser()
    except Exception:
        os_user = str(environ.get("USER") or "unknown")
    try:
        uid = os.getuid()
    except Exception:
        uid = -1

    try:
        in_tty = bool(in_stream.isatty())
    except Exception:
        in_tty = False
    try:
        out_tty = bool(out_stream.isatty())
    except Exception:
        out_tty = False
    interactive_tty = in_tty and out_tty

    tty_path: str | None = None
    if in_tty:
        try:
            fd = in_stream.fileno()
            tty_path = os.ttyname(fd)
        except Exception:
            tty_path = None

    harness = _detect_agent_harness_env(environ)
    explicit = (cli_executed_by or "").strip() or None
    if explicit:
        executor_id = explicit
    elif harness:
        executor_id = f"agent:{harness}"
    else:
        executor_id = f"os:{os_user}"

    lower_id = executor_id.lower()
    if harness or lower_id.startswith(("agent:", "fi-", "bot:")):
        executor_class = "AGENT"
    elif interactive_tty:
        executor_class = "HUMAN_TTY"
    else:
        executor_class = "NON_INTERACTIVE_CLI"

    return {
        "executor_id": executor_id,
        "executor_class": executor_class,
        "os_user": os_user,
        "uid": uid,
        "interactive_tty": interactive_tty,
        "tty": tty_path,
        "ssh_session": bool(environ.get("SSH_CONNECTION") or environ.get("SSH_TTY")),
        "agent_harness": harness,
        "pid": os.getpid(),
    }


def _resolve_session_dirs(session_dirs: tuple[Path, ...] | None) -> tuple[Path, ...]:
    if session_dirs is not None:
        return tuple(Path(p) for p in session_dirs)
    env_dirs = os.environ.get("ARIFOS_SESSION_DIRS")
    if env_dirs is not None:
        return tuple(Path(p) for p in env_dirs.split(":") if p.strip())
    return DEFAULT_SESSION_DIRS


def _resolve_runtime_sessions_path(runtime_sessions_path: Path | None) -> Path:
    if runtime_sessions_path is not None:
        return Path(runtime_sessions_path)
    env_path = os.environ.get("ARIFOS_RUNTIME_SESSIONS")
    if env_path:
        return Path(env_path)
    return DEFAULT_RUNTIME_SESSIONS_PATH


def _is_record_expired(rec: dict[str, Any], now_dt: datetime) -> bool:
    exp_unix = rec.get("expires_at_unix")
    if exp_unix is not None:
        try:
            if now_dt.timestamp() >= float(exp_unix):
                return True
        except (TypeError, ValueError):
            return True
    exp_iso = rec.get("expires_at")
    if exp_iso is not None and str(exp_iso).strip() != "":
        exp_dt = _parse_iso_dt(exp_iso)
        if exp_dt is None or now_dt >= exp_dt:
            return True
    return False


def _jwt_act_v2_expired(token: Any, now_dt: datetime) -> bool:
    if not isinstance(token, str) or not token.startswith("act_v2."):
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return True
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        exp = payload.get("exp")
        if exp is not None and now_dt.timestamp() >= float(exp):
            return True
    except Exception:
        return True
    return False


def verify_auth_evidence(
    auth_method: str,
    auth_evidence: str | None,
    *,
    expected_actor: str | None = None,
    session_dirs: tuple[Path, ...] | None = None,
    runtime_sessions_path: Path | None = None,
    tty_info: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify actor authentication evidence against live stores, signatures, or TTY.

    Free text alone NEVER authenticates. When expected_actor is given, session
    and signed-token owner claims must match expected_actor.
    Returns (authenticated, verification_status, verified_claims).
    """
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    exp_actor = (expected_actor or "").strip().lower()

    evidence = (auth_evidence or "").strip()
    if auth_method == DEFAULT_AUTH_METHOD:
        return False, "UNAUTHENTICATED_METHOD", None
    if auth_method not in AUTHENTICATED_METHODS:
        return False, "UNKNOWN_AUTH_METHOD", None
    if not evidence:
        return False, "AUTH_EVIDENCE_MISSING", None

    if auth_method == "authenticated_session":
        match = _SESSION_ID_RE.search(evidence)
        if not match:
            return False, "INVALID_SESSION_ID_FORMAT", None
        sid = match.group(1)

        for sdir in _resolve_session_dirs(session_dirs):
            if not sdir.is_dir():
                continue
            try:
                candidates = sorted(sdir.glob("*-session.json"))
            except OSError:
                continue
            for path in candidates:
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(rec, dict) or rec.get("session_id") != sid:
                    continue
                if not (rec.get("actor_verified") is True or rec.get("identity_verified") is True):
                    return False, "SESSION_NOT_FOUND_OR_UNVERIFIED", None
                if _is_record_expired(rec, now_dt) or _jwt_act_v2_expired(rec.get("session_token"), now_dt):
                    return False, "SESSION_EXPIRED", None
                sess_actor = str(rec.get("actor_id") or "").strip().lower()
                if not sess_actor:
                    return False, "SESSION_ACTOR_MISSING", None
                if exp_actor and sess_actor != exp_actor:
                    return False, f"SESSION_ACTOR_MISMATCH:{sess_actor}!={exp_actor}", None
                return (
                    True,
                    "VERIFIED_SESSION",
                    {
                        "session_id": sid,
                        "source": str(path),
                        "session_actor_id": rec.get("actor_id"),
                        "actor_verified": True,
                    },
                )

        rt_path = _resolve_runtime_sessions_path(runtime_sessions_path)
        if rt_path.is_file():
            try:
                data = json.loads(rt_path.read_text(encoding="utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict):
                sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else data
                rec = sessions.get(sid) if isinstance(sessions, dict) else None
                if isinstance(rec, dict):
                    if not (rec.get("actor_verified") is True or rec.get("identity_verified") is True):
                        return False, "SESSION_NOT_FOUND_OR_UNVERIFIED", None
                    if _is_record_expired(rec, now_dt):
                        return False, "SESSION_EXPIRED", None
                    sess_actor = str(rec.get("actor_id") or "").strip().lower()
                    if not sess_actor:
                        return False, "SESSION_ACTOR_MISSING", None
                    if exp_actor and sess_actor != exp_actor:
                        return False, f"SESSION_ACTOR_MISMATCH:{sess_actor}!={exp_actor}", None
                    return (
                        True,
                        "VERIFIED_SESSION",
                        {
                            "session_id": sid,
                            "source": str(rt_path),
                            "session_actor_id": rec.get("actor_id"),
                            "actor_verified": True,
                        },
                    )

        return False, "SESSION_NOT_FOUND_OR_UNVERIFIED", None

    if auth_method == "authenticated_signed":
        match = _ACT_V2_RE.search(evidence)
        if not match:
            return False, "INVALID_SIGNATURE_FORMAT", None
        token = match.group(1)
        failure_code: list[str] = []
        try:
            from arifosmcp.runtime.act_token import verify_act

            claims = verify_act(token, now=now_dt.timestamp(), failure_code=failure_code)
        except Exception as exc:
            return False, f"SIGNATURE_VERIFY_ERROR:{type(exc).__name__}", None
        if not isinstance(claims, dict) or claims.get("av") is not True:
            return False, (failure_code[0] if failure_code else "INVALID_SIGNATURE"), None
        claim_actor = str(claims.get("actor") or "").strip().lower()
        if not claim_actor:
            return False, "TOKEN_ACTOR_MISSING", None
        if exp_actor and claim_actor != exp_actor:
            return False, f"TOKEN_ACTOR_MISMATCH:{claim_actor}!={exp_actor}", None
        return (
            True,
            "VERIFIED_ED25519_ACT",
            {
                "sid": claims.get("sid"),
                "actor": claims.get("actor"),
                "kid": claims.get("kid"),
            },
        )

    if auth_method == "authenticated_tty":
        info = tty_info if isinstance(tty_info, dict) else detect_executor()
        tty_path = info.get("tty")
        if (
            info.get("interactive_tty") is not True
            or not tty_path
            or info.get("agent_harness") is not None
            or str(tty_path) not in evidence
        ):
            return False, "TTY_NOT_INTERACTIVE", None
        if info.get("tty_verified") is not True:
            try:
                st = os.stat(str(tty_path))
                if st.st_uid != os.getuid():
                    return False, "TTY_OWNER_MISMATCH", None
            except OSError:
                return False, "TTY_NOT_INTERACTIVE", None
        return (
            True,
            "VERIFIED_INTERACTIVE_TTY",
            {
                "tty": str(tty_path),
                "os_user": info.get("os_user"),
                "ssh_session": bool(info.get("ssh_session")),
            },
        )

    return False, "UNKNOWN_AUTH_METHOD", None


def _qualification_blocker(
    *,
    act_type: str,
    test: bool,
    authenticated: bool,
    subject_id: str | None,
    subject_hash: str | None,
    outcome_witness_hash: str | None,
    executor_class: str = "NON_INTERACTIVE_CLI",
    agent_harness: str | None = None,
) -> str | None:
    """Return the reason this row cannot qualify, or None when it qualifies."""
    if test:
        return "TEST_RECORD"
    if str(executor_class or "").strip().upper() == "AGENT" or agent_harness is not None:
        return "AGENT_EXECUTOR_DISQUALIFIED"
    if act_type not in POSITIVE_ACT_TYPES:
        return "NON_POSITIVE_ACT"
    if not authenticated:
        return "ACTOR_AUTHENTICATION_UNVERIFIED"
    if not subject_id or not subject_hash:
        return "SUBJECT_UNBOUND"
    if act_type == "acceptance" and not outcome_witness_hash:
        return "OUTCOME_UNBOUND"
    return None


def _append_guard(
    *, qualifies: bool, target: Path, allow_nonqualifying: bool
) -> str | None:
    """Refuse to append a non-qualifying row to the PRODUCTION witness ledger.

    A row that cannot qualify still enters ``probe_human_witness``'s
    denominator (it counts every non-empty line), so writing one would move
    F3 without adding a witness. A "warning + write" is not enough: the write
    itself is the pollution. Scratch/derived ledgers are unaffected, and an
    explicit ``--allow-nonqualifying`` override exists for deliberate
    operator use.
    """
    if target == WITNESS_PATH and not qualifies and not allow_nonqualifying:
        return (
            "NON_QUALIFYING_ROW_ON_PRODUCTION_LEDGER — this row cannot qualify, "
            "and every line in the production ledger is counted in F3's "
            "denominator. Nothing was written."
        )
    return None


def build_witness_row(
    *,
    act_type: str,
    statement: str,
    actor: str,
    subject_id: str | None = None,
    subject_hash: str | None = None,
    subject_type: str = "f6_meter_report",
    scope: str | None = None,
    auth_method: str = DEFAULT_AUTH_METHOD,
    auth_evidence: str | None = None,
    outcome_witness_id: str | None = None,
    outcome_witness_hash: str | None = None,
    expires_at: str | None = None,
    supersedes: str | None = None,
    test: bool = False,
    recorded_by: str = "f6_witness_review.py",
    executor_info: dict[str, Any] | None = None,
    report: dict | None = None,
    report_sha256: str | None = None,
    now: str | None = None,
    session_dirs: tuple[Path, ...] | None = None,
    runtime_sessions_path: Path | None = None,
    tty_info: dict[str, Any] | None = None,
) -> dict:
    """Build one v2 witness row. Pure aside from read-only auth verification.

    Raises WitnessBindingError when a mandatory binding for the act type is
    absent. The caller must not fall back to writing an ambiguous record.
    """
    statement = (statement or "").strip()
    if not statement:
        raise WitnessBindingError("STATEMENT_REQUIRED")
    if act_type not in ACT_TYPES:
        raise WitnessBindingError(f"UNKNOWN_ACT_TYPE: {act_type!r}")
    if auth_method not in AUTH_METHODS:
        raise WitnessBindingError(f"UNKNOWN_AUTH_METHOD: {auth_method!r}")

    if act_type != "statement" and not (subject_id and subject_hash):
        raise WitnessBindingError(
            f"SUBJECT_BINDING_REQUIRED for act_type={act_type!r} "
            "(need subject_id + subject_hash)"
        )
    if act_type == "acceptance":
        if not outcome_witness_hash:
            raise WitnessBindingError(
                "OUTCOME_BINDING_REQUIRED for act_type='acceptance' "
                "(need outcome_witness_hash — the act must bind to a witnessed outcome)"
            )
        sh_norm = str(subject_hash or "").strip().lower()
        oh_norm = str(outcome_witness_hash or "").strip().lower()
        if not _HEX64_RE.match(sh_norm) or not _HEX64_RE.match(oh_norm) or sh_norm != oh_norm:
            raise WitnessBindingError(
                "REPORT_HASH_MISMATCH: acceptance requires equal 64-hex subject_hash and outcome_witness_hash"
            )
        if report_sha256 is not None:
            rh_norm = str(report_sha256).strip().lower()
            if not _HEX64_RE.match(rh_norm) or sh_norm != rh_norm:
                raise WitnessBindingError(
                    f"REPORT_HASH_MISMATCH: subject_hash={sh_norm} report_sha256={rh_norm}"
                )

    exec_info = dict(executor_info) if isinstance(executor_info, dict) else detect_executor()
    auth_now = _parse_iso_dt(now) if now else None
    auth_ok, auth_reason, auth_meta = verify_auth_evidence(
        auth_method,
        auth_evidence,
        expected_actor=actor,
        session_dirs=session_dirs,
        runtime_sessions_path=runtime_sessions_path,
        tty_info=tty_info if tty_info is not None else exec_info,
        now=auth_now,
    )
    blocker = _qualification_blocker(
        act_type=act_type,
        test=bool(test),
        authenticated=auth_ok,
        subject_id=subject_id,
        subject_hash=subject_hash,
        outcome_witness_hash=outcome_witness_hash,
        executor_class=str(exec_info.get("executor_class") or "NON_INTERACTIVE_CLI"),
        agent_harness=exec_info.get("agent_harness"),
    )
    qualifies = blocker is None
    at = now or _now_iso()
    rid_seed = f"{at}|{actor}|{act_type}|{subject_hash or ''}|{statement}"
    stamp = at.replace("-", "").replace(":", "").replace("+0000", "Z")
    record_id = f"hw2-{stamp}-{_sha256_text(rid_seed)[:8]}"

    delegated = (
        exec_info.get("executor_class") == "AGENT"
        or exec_info.get("executor_id") != f"os:{actor}"
    )

    provenance = {
        "qualification": "QUALIFIED" if qualifies else f"NOT_QUALIFIED:{blocker}",
        "object_binding": "subject_hash" if subject_hash else "NONE",
        "outcome_binding": "outcome_witness_hash" if outcome_witness_hash else "NONE",
        "auth": {
            "method": auth_method,
            "evidence_present": bool((auth_evidence or "").strip()),
            "authenticated": auth_ok,
            "verification_status": auth_reason,
        },
        "executor": exec_info,
        "delegated_execution": delegated,
        "statement_source": "human_verbatim",
        "tool_version": "f6_witness_review.py/v2.1",
    }

    row: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_id": record_id,
        "recorded_at": at,
        "effective_at": at,
        # Compatibility keys: meters._witness_status reads `at`; legacy readers read these.
        "at": at,
        "event": "f6_meter_review",
        "actor_id": actor,
        "actor_class": "HUMAN",
        "executed_by": exec_info,
        "actor_authentication": {
            "method": auth_method,
            "evidence": auth_evidence,
            "authenticated": auth_ok,
            "verification_status": auth_reason,
            "verified_claims": auth_meta,
        },
        "act_type": act_type,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "subject_hash": subject_hash,
        "scope": scope,
        "outcome_witness_id": outcome_witness_id,
        "outcome_witness_hash": outcome_witness_hash,
        "decision": DECISION_BY_ACT[act_type],
        "statement": statement,
        "recorded_by": recorded_by,
        "recording_method": "f6_witness_review.py --confirm (v2.1)",
        "provenance": provenance,
        "test": bool(test),
        "expires_at": expires_at,
        "supersedes": supersedes,
        "tool": "scripts/f6_witness_review.py",
        "human_witness": qualifies,
    }
    if report is not None:
        row["meters"] = {
            str(m.get("meter_id")): {
                "result": m.get("result"),
                "measurement": m.get("measurement"),
            }
            for m in report.get("meters", [])
        }
        row["f6_overall_at_review"] = report.get("f6_overall")
    if report_sha256:
        row["report_sha256"] = report_sha256

    row["source_record_hash"] = _sha256_text(
        json.dumps(row, sort_keys=True, default=str)
    )
    return row


def append_witness_row(row: dict, witness_path: Path | None = None) -> Path:
    """Append one row as a single JSONL line. Returns the path written."""
    target = witness_path or Path(
        os.environ.get("ARIFOS_HUMAN_WITNESS", str(WITNESS_PATH))
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return target


def confirm(
    statement: str,
    actor: str = "arif",
    *,
    act_type: str = "statement",
    subject_id: str | None = None,
    subject_hash: str | None = None,
    subject_type: str = "f6_meter_report",
    scope: str | None = None,
    auth_method: str = DEFAULT_AUTH_METHOD,
    auth_evidence: str | None = None,
    outcome_witness_id: str | None = None,
    outcome_witness_hash: str | None = None,
    expires_at: str | None = None,
    supersedes: str | None = None,
    test: bool = False,
    allow_nonqualifying: bool = False,
    report_bundle: dict | None = None,
    expected_report_hash: str | None = None,
    executor_info: dict[str, Any] | None = None,
    cli_executed_by: str | None = None,
    bind_report_as_outcome: bool = False,
) -> int:
    statement = (statement or "").strip()
    if not statement:
        print(
            "REFUSED: --confirm requires --statement with the human's own words. "
            "An empty or machine-composed statement is not a witness act.",
            file=sys.stderr,
        )
        return 2

    target = Path(os.environ.get("ARIFOS_HUMAN_WITNESS", str(WITNESS_PATH)))
    if test and target == WITNESS_PATH:
        print(
            "REFUSED: --test may not append to the production witness ledger. "
            "Set ARIFOS_HUMAN_WITNESS to a scratch path for test rows.",
            file=sys.stderr,
        )
        return 2

    exec_info = dict(executor_info) if isinstance(executor_info, dict) else detect_executor(cli_executed_by)
    if (
        str(exec_info.get("executor_class") or "").strip().upper() == "AGENT"
        or exec_info.get("agent_harness") is not None
    ):
        print(
            f"REFUSED: AGENT_EXECUTOR_DISQUALIFIED ({exec_info.get('executor_id')}) — "
            "an agent cannot execute --confirm to witness for a human. Nothing was written.",
            file=sys.stderr,
        )
        return 2

    # Verify auth BEFORE append guard / report work so fake auth never hits production ledger.
    auth_ok, auth_reason, _ = verify_auth_evidence(
        auth_method,
        auth_evidence,
        expected_actor=actor,
        tty_info=exec_info,
    )
    if auth_method in AUTHENTICATED_METHODS and not auth_ok and target == WITNESS_PATH:
        print(
            f"REFUSED: AUTH_VERIFICATION_FAILED ({auth_reason}). Nothing was written.",
            file=sys.stderr,
        )
        return 2

    # Resolve effective bindings for eligibility check before production append guard.
    eff_subject_id = subject_id
    eff_subject_hash = subject_hash
    eff_outcome_id = outcome_witness_id
    eff_outcome_hash = outcome_witness_hash
    if bind_report_as_outcome and act_type == "acceptance":
        # Sentinel hash for pre-check when bundle is not yet built.
        eff_subject_id = eff_subject_id or "f6_meter_report:pending"
        eff_subject_hash = eff_subject_hash or "pending"
        eff_outcome_hash = eff_outcome_hash or "pending"

    blocker = _qualification_blocker(
        act_type=act_type,
        test=bool(test),
        authenticated=auth_ok,
        subject_id=eff_subject_id,
        subject_hash=eff_subject_hash,
        outcome_witness_hash=eff_outcome_hash,
        executor_class=str(exec_info.get("executor_class") or "NON_INTERACTIVE_CLI"),
        agent_harness=exec_info.get("agent_harness"),
    )
    refusal = _append_guard(
        qualifies=blocker is None,
        target=target,
        allow_nonqualifying=allow_nonqualifying,
    )
    if refusal:
        print(f"REFUSED: {refusal}", file=sys.stderr)
        print(
            f"  auth_status={auth_reason} blocker={blocker}. "
            "To record a qualifying act: run `f6_witness.py` interactively, or pass "
            "--act-type authorization|acceptance --report-file <frozen.json> "
            "--auth-method authenticated_session|authenticated_signed "
            "--auth-evidence <verified-ref>.",
            file=sys.stderr,
        )
        return 2

    # Single report evaluation / snapshot load — never call build_report() twice.
    bundle = report_bundle if report_bundle is not None else build_report()
    report = bundle["report"]
    report_sha = bundle["report_sha256"]

    if expected_report_hash and expected_report_hash.strip().lower() != report_sha.lower():
        print(
            f"REFUSED: REPORT_HASH_MISMATCH expected={expected_report_hash.strip()} actual={report_sha}. "
            "Nothing was written.",
            file=sys.stderr,
        )
        return 2

    if act_type == "acceptance":
        if bind_report_as_outcome:
            if subject_hash and subject_hash.strip().lower() != report_sha.lower():
                print(
                    f"REFUSED: REPORT_HASH_MISMATCH subject_hash={subject_hash.strip()} report_sha256={report_sha}. "
                    "Nothing was written.",
                    file=sys.stderr,
                )
                return 2
            subject_hash = report_sha
            subject_id = subject_id or f"f6_meter_report:{report_sha[:8]}"
            outcome_witness_id = outcome_witness_id or f"f6_meter_report:{report_sha[:8]}"
            outcome_witness_hash = report_sha
        else:
            sh_norm = str(subject_hash or "").strip().lower()
            oh_norm = str(outcome_witness_hash or "").strip().lower()
            if (
                not _HEX64_RE.match(sh_norm)
                or not _HEX64_RE.match(oh_norm)
                or not (sh_norm == oh_norm == report_sha.lower())
            ):
                print(
                    f"REFUSED: REPORT_HASH_MISMATCH subject_hash={subject_hash!r} "
                    f"outcome_witness_hash={outcome_witness_hash!r} report_sha256={report_sha}. "
                    "Nothing was written.",
                    file=sys.stderr,
                )
                return 2

    try:
        row = build_witness_row(
            act_type=act_type,
            statement=statement,
            actor=actor,
            subject_id=subject_id,
            subject_hash=subject_hash,
            subject_type=subject_type,
            scope=scope,
            auth_method=auth_method,
            auth_evidence=auth_evidence,
            outcome_witness_id=outcome_witness_id,
            outcome_witness_hash=outcome_witness_hash,
            expires_at=expires_at,
            supersedes=supersedes,
            test=test,
            executor_info=exec_info,
            report=report,
            report_sha256=report_sha,
            tty_info=exec_info,
        )
    except WitnessBindingError as exc:
        print(
            f"REFUSED: {exc}. A row with missing bindings would be an ambiguous "
            "record; nothing was written.",
            file=sys.stderr,
        )
        return 2

    if allow_nonqualifying and not row["human_witness"]:
        row["provenance"]["non_qualifying_override"] = True

    target = append_witness_row(row)
    print(f"WITNESS_RECORDED {target} at={row['recorded_at']} actor={actor}")
    print(f"report_sha256={row['report_sha256']}")
    print(
        f"act_type={row['act_type']} decision={row['decision']} "
        f"qualifies={row['human_witness']} "
        f"({row['provenance']['qualification']})"
    )
    print(
        f"executed_by={exec_info.get('executor_id')} ({exec_info.get('executor_class')}) "
        f"auth={row['actor_authentication']['verification_status']}"
    )
    if not row["human_witness"]:
        print(
            "NOTE: this row is recorded as evidence but does NOT qualify as a "
            "positive human witness. Bind subject/outcome and authenticate the "
            "actor to qualify."
        )
    return 0


def _print_report(bundle: dict) -> None:
    report = bundle["report"]
    print("F6 MARUAH — six system-behavior meters (machine proposes; human confirms)")
    print(f"report sha256: {bundle['report_sha256']}")
    print(f"generated_at : {report.get('generated_at')}")
    print(f"f6_overall   : {report.get('f6_overall')}  floor: {report.get('f6_floor_status')}")
    print(f"witness      : {report.get('witness_states')}")
    print("-" * 78)
    for m in report.get("meters", []):
        print(
            f"{m.get('meter_id'):<28} result={m.get('result'):<14} "
            f"measurement={m.get('measurement'):<11} witness={m.get('witness')}"
        )
        reason = str(m.get("result_reason") or "")
        if reason:
            print(f"    reason: {reason[:160]}")
    print("-" * 78)


def render(freeze_to: Path | None = None) -> int:
    bundle = build_report()
    _print_report(bundle)
    if freeze_to is not None:
        snap = write_report_snapshot(bundle, Path(freeze_to))
        print(f"frozen_report: {snap}")
    print("To witness interactively (no flags, no quotes):")
    print("  python3 /root/arifOS/scripts/f6_witness.py")
    print("  (or: f6_witness_review.py --interactive)")
    print("Non-interactive with frozen report:")
    print(
        "  f6_witness_review.py --confirm --act-type acceptance "
        "--report-file <frozen.json> --bind-report-as-outcome "
        "--auth-method authenticated_session --auth-evidence <SEAL-id> "
        "--statement '<your own words>'"
    )
    return 0


def interactive(
    actor: str = "arif",
    *,
    input_fn=input,
    stdin: Any = None,
    stdout: Any = None,
    env: Mapping[str, str] | None = None,
    report_bundle: dict | None = None,
    tty_info_override: dict[str, Any] | None = None,
) -> int:
    """Interactive zero-flag witness flow: display frozen report, read words, record."""
    tty_info = (
        dict(tty_info_override)
        if isinstance(tty_info_override, dict)
        else detect_executor(stdin=stdin, stdout=stdout, env=env)
    )
    if not tty_info.get("interactive_tty") or tty_info.get("agent_harness"):
        print(
            "REFUSED: interactive witness requires a live human TTY "
            "(not an agent harness or non-interactive pipe).",
            file=sys.stderr,
        )
        return 2

    bundle = report_bundle if report_bundle is not None else build_report()
    frozen_sha = bundle["report_sha256"]
    _print_report(bundle)
    print(f"Sahkan laporan {frozen_sha[:12]} di atas.")
    print(
        'Taip ayat penerimaan hang dan tekan Enter (mula dengan "REJECT:" atau '
        '"DEFER:" untuk tolak/tangguh; tekan Enter kosong untuk batal):'
    )
    try:
        raw = str(input_fn("> ")).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nDibatalkan. Tiada rekod ditulis.")
        return 0
    if not raw:
        print("Dibatalkan. Tiada rekod ditulis.")
        return 0

    upper = raw.upper()
    if upper.startswith("REJECT:"):
        act_type = "rejection"
        allow_nonqualifying = True
    elif upper.startswith("DEFER:"):
        act_type = "deferral"
        allow_nonqualifying = True
    else:
        act_type = "acceptance"
        allow_nonqualifying = False

    auth_evidence = (
        f"tty:{tty_info.get('tty')} user={tty_info.get('os_user')} "
        f"ssh={bool(tty_info.get('ssh_session'))}"
    )
    subject_id = f"f6_meter_report:{frozen_sha[:8]}"
    return confirm(
        statement=raw,
        actor=actor,
        act_type=act_type,
        subject_id=subject_id,
        subject_hash=frozen_sha,
        outcome_witness_id=subject_id if act_type == "acceptance" else None,
        outcome_witness_hash=frozen_sha if act_type == "acceptance" else None,
        auth_method="authenticated_tty",
        auth_evidence=auth_evidence,
        report_bundle=bundle,
        expected_report_hash=frozen_sha,
        executor_info=tty_info,
        allow_nonqualifying=allow_nonqualifying,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="show frozen report, read human statement from TTY (no flags/quotes), and record",
    )
    ap.add_argument("--confirm", action="store_true", help="record a human witness act")
    ap.add_argument(
        "--statement", default="", help="the human's own words (required with --confirm)"
    )
    ap.add_argument("--actor", default="arif", help="human actor id (default: arif)")
    ap.add_argument(
        "--executed-by",
        default=None,
        help="explicit executor identity label (recorded separately from --actor)",
    )
    ap.add_argument(
        "--act-type",
        default="statement",
        choices=list(ACT_TYPES),
        help="what the human is doing (default: statement — never qualifies alone)",
    )
    ap.add_argument("--subject-id", default=None, help="ID of the object the act is about")
    ap.add_argument("--subject-hash", default=None, help="sha256 of that object")
    ap.add_argument("--subject-type", default="f6_meter_report")
    ap.add_argument("--scope", default=None)
    ap.add_argument(
        "--freeze-to",
        default=None,
        help="render mode: save frozen meter report snapshot JSON to this path",
    )
    ap.add_argument(
        "--report-file",
        default=None,
        help="confirm mode: load and verify a frozen report snapshot JSON instead of re-evaluating",
    )
    ap.add_argument(
        "--expected-report-hash",
        default=None,
        help="confirm mode: refuse if the report sha256 does not match this exact hex digest",
    )
    ap.add_argument(
        "--bind-report-as-outcome",
        action="store_true",
        help="for act_type=acceptance: bind the rendered/frozen meter report as the outcome witness",
    )
    ap.add_argument(
        "--auth-method",
        default=DEFAULT_AUTH_METHOD,
        choices=list(AUTH_METHODS),
        help="how the human was authenticated (default: none — row does not qualify)",
    )
    ap.add_argument("--auth-evidence", default=None, help="reference to the auth proof")
    ap.add_argument(
        "--expires-at", default=None, help="explicit expiry (ISO); omitted = none declared"
    )
    ap.add_argument("--supersedes", default=None, help="record_id this row supersedes")
    ap.add_argument("--test", action="store_true", help="explicit test row (never qualifies)")
    ap.add_argument(
        "--allow-nonqualifying",
        action="store_true",
        help="operator override: permit a non-qualifying row on the PRODUCTION ledger",
    )
    a = ap.parse_args(argv)

    if a.interactive:
        return interactive(actor=a.actor)

    if not a.confirm:
        return render(freeze_to=Path(a.freeze_to) if a.freeze_to else None)

    bundle: dict | None = None
    if a.report_file:
        try:
            bundle = load_report_snapshot(Path(a.report_file))
        except WitnessBindingError as exc:
            print(f"REFUSED: {exc}. Nothing was written.", file=sys.stderr)
            return 2

    return confirm(
        a.statement,
        a.actor,
        act_type=a.act_type,
        subject_id=a.subject_id,
        subject_hash=a.subject_hash,
        subject_type=a.subject_type,
        scope=a.scope,
        auth_method=a.auth_method,
        auth_evidence=a.auth_evidence,
        expires_at=a.expires_at,
        supersedes=a.supersedes,
        test=a.test,
        allow_nonqualifying=a.allow_nonqualifying,
        report_bundle=bundle,
        expected_report_hash=a.expected_report_hash,
        cli_executed_by=a.executed_by,
        bind_report_as_outcome=a.bind_report_as_outcome,
    )


if __name__ == "__main__":
    raise SystemExit(main())
