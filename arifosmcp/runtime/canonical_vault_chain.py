"""
canonical_vault_chain.py — F-004 VAULT REPLAY INTEGRITY

Single chain model for VAULT999 constitutional seals:
  append → durable receipt → verify (hash + link) → replay (genesis→head)

Invariant:
  Every sealed consequence must be independently verifiable and
  deterministically replayable from genesis to head, with no silent gaps.

Doctrine:
  - Historical gaps are classified, never rewritten.
  - Head pointer is DERIVED from chain tail (cache only).
  - One envelope, one path, one sequence allocator.
  - Negative tests assert exact failure classes.

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

# ── Paths (single canonical namespace) ────────────────────────────

DEFAULT_VAULT_DIR = Path(
    os.environ.get(
        "ARIFOS_CANONICAL_VAULT_DIR",
        "/root/.local/share/arifos/vault999",
    )
)
CHAIN_FILENAME = "seal_chain.jsonl"
HEAD_FILENAME = "seal_chain_head.json"
ALLOC_FILENAME = "seal_seq_allocator.json"
LOCK_FILENAME = "seal_chain.append.lock"
# GOV-02 (F13 2026-09-12 "no rewrite, read-only annotate; verifier consume"):
# one JSON object per line, schema arifos.chain-annotation/v1. Link-family
# divergences (CHAIN_BREAK / HISTORICAL_LINK_GAP) whose position AND hash
# pair match an annotation are classified EXPLAINED — recorded, visible,
# never silent, never a rewrite of the chain.
ANNOTATIONS_FILENAME = "seal_chain_annotations.jsonl"
ANNOTATION_SCHEMA = "arifos.chain-annotation/v1"

# Epoch marker: receipts after this boundary must use full envelope.
# Historical lines before first CANONICAL epoch seal are classified HISTORICAL_*.
CANONICAL_EPOCH_ID = "F004-CANONICAL-2026-07-17"

GENESIS_PREV_HASH = "genesis"

# ═══════════════════════════════════════════════════════════════════════════════
# VAULT999-SIG (G1, Fasa 1 Kernel Immutable Floor, 2026-08-30)
# ═══════════════════════════════════════════════════════════════════════════════
# The F-004 chain is hash-LINKED but was not AUTHENTICATED: append_receipt
# accepted signature="" and verify_chain never checked it (SIGNATURE_FAIL /
# WRONG_KEY were defined but never raised). Anyone with write access to
# seal_chain.jsonl could rewrite history self-consistently.
#
# VAULT999-SIG closes that: every canonical receipt appended while a vault
# HMAC key is configured is signed (full HMAC-SHA256, 256-bit) over its
# receipt_hash. verify_chain re-checks every signed entry and — after the
# first signed entry (the VAULT-SIG-1 cutover point) — flags unsigned
# canonical entries. Historical entries are NEVER rewritten ("gaps are
# classified, never rewritten").
#
# Activation ladder (F1: reversible-by-git until enforced):
#   ARIFOS_VAULT_HMAC_KEY / ARIFOS_VAULT_HMAC_KEY_FILE — key material.
#     Absent → signing disabled (dev/local), enforcement impossible.
#   ARIFOS_VAULT_SIG_ENFORCE=1 — 888_HOLD-gated production posture:
#     - append without a key FAILS CLOSED (SIG_ENFORCE_NO_KEY);
#     - unsigned canonical entries after the cutover seq are SIGNATURE_FAIL
#       gaps (chain goes red). Default (unset) = warn mode: signed entries
#       are still verified; unsigned post-cutover entries are counted in
#       `unsigned_after_cutover` (auditor-visible, chain stays green).
#
# Independent audit path: tools/audit_verify.py verifies a COPY of the chain
# offline with the same key — no trust in the running system required.
SIG_EPOCH_ID = "VAULT-SIG-1"
SIG_KEY_ID = "vault-hmac-1"
SIG_PREFIX = "hmac-sha256:"


def _vault_hmac_key() -> bytes | None:
    """Vault signing key from env or key file. None → signing unavailable."""
    secret = os.environ.get("ARIFOS_VAULT_HMAC_KEY")
    if not secret:
        secret_file = os.environ.get("ARIFOS_VAULT_HMAC_KEY_FILE")
        if secret_file:
            try:
                secret = Path(secret_file).read_text(encoding="utf-8").strip()
            except OSError:
                secret = None
    return secret.encode("utf-8") if secret else None


def _sig_enforce() -> bool:
    """F13 2026-10-24 (Arif): DEFAULT ON — fail-closed. Without a signing key,
    append_receipt refuses (SIG_ENFORCE_NO_KEY); an unsigned row never lands.
    Explicit opt-out for documented mirroring flows:
    ARIFOS_VAULT_SIG_ENFORCE=0|false|no|off."""
    return os.environ.get("ARIFOS_VAULT_SIG_ENFORCE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _sign_receipt_hash(receipt_hash: str, key: bytes) -> str:
    """Full 256-bit HMAC-SHA256 over the receipt_hash string."""
    return SIG_PREFIX + hmac.new(key, receipt_hash.encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_receipt_signature(receipt_hash: str, signature: str, key: bytes) -> bool:
    """Constant-time comparison of the expected vs recorded signature."""
    if not signature.startswith(SIG_PREFIX):
        return False
    expected = _sign_receipt_hash(receipt_hash, key)
    return hmac.compare_digest(signature, expected)


class GapClass(StrEnum):
    """Exact failure / discontinuity classes — never silent."""

    HISTORICAL_LINK_GAP = "HISTORICAL_LINK_GAP"
    HISTORICAL_CORRUPT_LINE = "HISTORICAL_CORRUPT_LINE"
    HISTORICAL_MISSING_FIELDS = "HISTORICAL_MISSING_FIELDS"
    CANONICAL_MISSING_FIELDS = "CANONICAL_MISSING_FIELDS"  # P0-VAULT999-INTEGRITY (2026-08-11)
    HASH_MISMATCH = "HASH_MISMATCH"
    CHAIN_BREAK = "CHAIN_BREAK"
    DUPLICATE_RECEIPT = "DUPLICATE_RECEIPT"
    SEQUENCE_COLLISION = "SEQUENCE_COLLISION"
    EPOCH_RESET = "EPOCH_RESET"
    SIGNATURE_FAIL = "SIGNATURE_FAIL"
    WRONG_KEY = "WRONG_KEY"
    TRUNCATED_TAIL = "TRUNCATED_TAIL"
    EMPTY_OK = "EMPTY_OK"
    CHECKPOINT_MISMATCH = "CHECKPOINT_MISMATCH"
    POST_CANONICAL_UNADMITTED = "POST_CANONICAL_UNADMITTED"


class VerifyStatus(StrEnum):
    VERIFIED = "verified"
    GAPS_FOUND = "gaps-found"
    NO_CHAIN = "no-chain"
    ERROR = "error"
    # P0-1 (888 audit 2026-09-05): chain green scoped to current epoch.
    # Historical gaps are classified + HMAC-bound by EPOCH_ATTESTATION.json —
    # never rewritten (F1). F-004 preserved: any gap at/after epoch start,
    # head mismatch, digest mismatch, or tampered attestation → gaps-found.
    EPOCH_CLEAN = "epoch-clean"


# GOV-02: gap classes consumable by chain annotations.
# Link-family classes require hash-pair matching (precision); historical
# structural classes (missing-fields / corrupt-line / epoch-reset) carry no
# hash pair and match on class + line_no only — still never a blanket skip.
_ANNOTATION_LINK_CLASSES = frozenset({GapClass.CHAIN_BREAK, GapClass.HISTORICAL_LINK_GAP})
# S1c 2026-11-10 (PLAN-2026-11-10-Q1, ARIF GO S1c): canonical-era defect
# classes join the structural family — a signature/hash defect is pinned to
# one row; class + line_no matching, hash-pair never required, blanket never.
_ANNOTATION_STRUCTURAL_CLASSES = frozenset(
    {
        GapClass.HISTORICAL_MISSING_FIELDS,
        GapClass.HISTORICAL_CORRUPT_LINE,
        GapClass.EPOCH_RESET,
        GapClass.SIGNATURE_FAIL,
        GapClass.HASH_MISMATCH,
    }
)
_ANNOTATION_CONSUMABLE_CLASSES = _ANNOTATION_LINK_CLASSES | _ANNOTATION_STRUCTURAL_CLASSES


# ── Envelope ─────────────────────────────────────────────────────

# Fields that participate in receipt_hash (canonical, sorted JSON).
_HASH_FIELDS = (
    "sequence",
    "previous_hash",
    "timestamp",
    "actor_id",
    "session_id",
    "trace_id",
    "operation_id",
    "tool_name",
    "input_hash",
    "authority_state",
    "decision_reference",
    "result_hash",
    "reversibility",
    "software_release",
    "epoch_id",
)


@dataclass
class ReceiptEnvelope:
    """Constitutional minimum record. Domain payload rides as result_hash only."""

    receipt_id: str
    sequence: int
    previous_hash: str
    receipt_hash: str
    timestamp: str
    actor_id: str
    actor_verification: dict[str, Any]
    session_id: str
    trace_id: str
    operation_id: str
    tool_name: str
    input_hash: str
    authority_state: str
    decision_reference: str
    result_hash: str
    reversibility: str
    software_release: str
    signature: str
    epoch_id: str = CANONICAL_EPOCH_ID
    # VAULT999-SIG: which key signed `signature` ("" = unsigned/historical).
    sig_key_id: str = ""
    # 888 F13 2026-10-21 (PATCH 4): enum-typed method of the seal `signature`
    # itself — DERIVED by the writer from the signature prefix, never
    # caller-supplied. Enum: hmac-sha256 | ed25519 | unsigned | unknown.
    # actor_verification.method describes ACTOR identity verification — a
    # different fact; it must not be read as the seal-signature method.
    sig_method: str = ""
    # Wire aliases for observatory / legacy readers
    seq: int | None = None
    prev_hash: str | None = None
    this_hash: str | None = None
    actor: str | None = None
    verdict: str = "SEAL"
    idempotency_key: str = ""
    # PACKET C (F13 2026-10-30, "F13 AUTHORIZE PACKET C"): per-row declaration
    # of the hash algorithm used for receipt_hash / prev_hash chaining. The
    # writer always computes sha256 (compute_receipt_hash), so this is DERIVED,
    # never caller-supplied — __post_init__ forces it. New rows carrying the
    # declaration let verify_vault_chain.py's chain_hash_integrity report
    # TAMPER on mismatch instead of UNMEASURED; legacy rows without it stay
    # readable and read as UNMEASURED on mismatch (F9) — history is never
    # rewritten. Sibling of sig_method (PATCH 4, 888 F13 2026-10-21).
    chain_hash_alg: str = "sha256"

    def __post_init__(self) -> None:
        if self.seq is None:
            self.seq = self.sequence
        if self.prev_hash is None:
            self.prev_hash = self.previous_hash
        if self.this_hash is None:
            self.this_hash = self.receipt_hash
        if self.actor is None:
            self.actor = self.actor_id
        # PACKET C: derived, never caller-supplied — the writer computes sha256.
        self.chain_hash_alg = "sha256"

        # ── OUT_OF_BAND_APPEND guard (seq 43 defect, F13 2026-10-24; deployed
        # 2026-11-03 per F13 word "deploy guard seq43 dulu") ─────────────────
        # An envelope whose operation_id is a prefix of its own receipt_hash
        # can only have been assembled with the digest computed BEFORE
        # operation_id was set. The stored body then can never reproduce the
        # stored hash (verify_chain reports HASH_MISMATCH). Refuse to build
        # the object so the malformed row cannot be appended — including by
        # a caller that bypasses append_receipt's assembly order. Coexists
        # with PACKET C chain_hash_alg (ratified 2026-10-30) — orthogonal.
        _op = str(self.operation_id or "").strip()
        _rh = str(self.receipt_hash or "").strip()
        if _op and _rh:
            _rh_bare = _rh[7:] if _rh.startswith("sha256:") else _rh
            if _rh_bare.startswith(_op):
                raise ValueError(
                    "OUT_OF_BAND_APPEND: operation_id is a prefix of its own "
                    "receipt_hash (digest computed before operation_id was set)"
                    " — envelope refused"
                )

    def to_wire(self) -> dict[str, Any]:
        d = asdict(self)
        # Keep both canonical and legacy keys for dual readers.
        return d


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def compute_receipt_hash(fields: dict[str, Any]) -> str:
    """Deterministic receipt hash over the constitutional envelope body."""
    body = {k: fields.get(k) for k in _HASH_FIELDS if k != "receipt_hash"}
    # previous_hash is included; receipt_hash is the output.
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return _sha256_hex(canonical)


def normalize_hash(value: Any) -> str | None:
    """Normalize hash strings for comparison (strip whitespace, allow bare hex)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return s


def hashes_equal(a: Any, b: Any) -> bool:
    """Compare hashes with prefix tolerance (sha256:hex vs bare hex)."""
    na, nb = normalize_hash(a), normalize_hash(b)
    if na is None or nb is None:
        return False
    if na == nb:
        return True

    # strip sha256: for bare compare
    def bare(x: str) -> str:
        return x[7:] if x.startswith("sha256:") else x

    return bare(na) == bare(nb)


# ── Path helpers ─────────────────────────────────────────────────


@dataclass
class VaultPaths:
    vault_dir: Path

    @property
    def chain(self) -> Path:
        return self.vault_dir / CHAIN_FILENAME

    @property
    def head(self) -> Path:
        return self.vault_dir / HEAD_FILENAME

    @property
    def allocator(self) -> Path:
        return self.vault_dir / ALLOC_FILENAME

    @property
    def lock(self) -> Path:
        return self.vault_dir / LOCK_FILENAME

    @property
    def annotations(self) -> Path:
        return self.vault_dir / ANNOTATIONS_FILENAME


def paths_for(vault_dir: Path | str | None = None) -> VaultPaths:
    return VaultPaths(Path(vault_dir) if vault_dir else DEFAULT_VAULT_DIR)


# ── File lock ────────────────────────────────────────────────────

_thread_lock = threading.RLock()


class _FileLock:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: Any = None

    def __enter__(self) -> _FileLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")  # noqa: SIM115
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *args: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


# ── Parse / walk ─────────────────────────────────────────────────


@dataclass
class ParsedLine:
    line_no: int
    raw: str
    entry: dict[str, Any] | None
    corrupt: bool
    corrupt_reason: str | None = None


def parse_chain_lines(chain_path: Path) -> list[ParsedLine]:
    if not chain_path.exists():
        return []
    out: list[ParsedLine] = []
    with open(chain_path, encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, start=1):
            raw = line.rstrip("\n")
            s = raw.strip()
            if not s:
                continue
            if not s.startswith("{"):
                out.append(
                    ParsedLine(
                        line_no=line_no,
                        raw=raw,
                        entry=None,
                        corrupt=True,
                        corrupt_reason="non_json_prefix",
                    )
                )
                continue
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError as exc:
                out.append(
                    ParsedLine(
                        line_no=line_no,
                        raw=raw,
                        entry=None,
                        corrupt=True,
                        corrupt_reason=f"json_decode:{exc}",
                    )
                )
                continue
            if not isinstance(parsed, dict):
                out.append(
                    ParsedLine(
                        line_no=line_no,
                        raw=raw,
                        entry=None,
                        corrupt=True,
                        corrupt_reason="non_dict",
                    )
                )
                continue
            out.append(ParsedLine(line_no=line_no, raw=raw, entry=parsed, corrupt=False))
    return out


def entry_this_hash(entry: dict[str, Any]) -> str | None:
    return normalize_hash(
        entry.get("this_hash")
        or entry.get("receipt_hash")
        or entry.get("hash")
        or entry.get("seal_hash")
        or entry.get("content_hash")
    )


def entry_prev_hash(entry: dict[str, Any]) -> str | None:
    return normalize_hash(
        entry.get("prev_hash")
        or entry.get("previous_hash")
        or entry.get("previous_id")
        or entry.get("parent_hash")
    )


def entry_sequence(entry: dict[str, Any]) -> Any:
    return entry.get("sequence", entry.get("seq"))


# ── Chain annotations (GOV-02 read-only explain layer) ───────────


def load_chain_annotations(vault_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Load seal_chain_annotations.jsonl if present. Tolerant parse: bad
    lines are skipped (warned), never fatal — annotations are an explain
    layer, not a chain component. Returns [] when the file is absent."""
    p = paths_for(vault_dir)
    if not p.annotations.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(p.annotations, encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                print(
                    f"[chain-annotations] WARN line {line_no}: parse error — skipped",
                    file=os.sys.stderr,
                )
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _annotation_matches(
    annotations: list[dict[str, Any]],
    *,
    line_no: int,
    gap_class: GapClass,
    expected_prev: str | None,
    got_prev: str | None,
) -> dict[str, Any] | None:
    """An annotation explains a gap when class + position match, and — for
    link-family gaps (CHAIN_BREAK / HISTORICAL_LINK_GAP) — the recorded and
    expected hashes BOTH match (prefix-tolerant). Structural historical
    classes (MISSING_FIELDS / CORRUPT_LINE / EPOCH_RESET) carry no hash pair;
    they match on target_gap_class + line_no. Legacy annotation records
    without target_gap_class are treated as link-family (v1 behavior).
    Precision by construction: wrong class, wrong line, or wrong hash pair
    never matches."""
    if gap_class not in _ANNOTATION_CONSUMABLE_CLASSES:
        return None
    for ann in annotations:
        target = ann.get("target_gap_class")
        if target is not None:
            if str(target) != str(gap_class):
                continue
        elif gap_class not in _ANNOTATION_LINK_CLASSES:
            # legacy record (no target class) only ever explained link family
            continue
        pos = ann.get("position") or {}
        if pos.get("line_no") != line_no:
            continue
        if gap_class in _ANNOTATION_LINK_CLASSES:
            rec_prev = ann.get("recorded_prev_hash")
            exp_prev = ann.get("expected_prev_under_current_hash")
            if rec_prev is None or exp_prev is None:
                continue
            if hashes_equal(rec_prev, got_prev) and hashes_equal(exp_prev, expected_prev):
                return ann
            continue
        # structural class: class + line matched
        return ann
    return None


def is_canonical_entry(entry: dict[str, Any]) -> bool:
    """True if entry claims the F-004 canonical envelope."""
    return (
        entry.get("epoch_id") == CANONICAL_EPOCH_ID
        or entry.get("envelope_version") == "f004-v1"
        or (
            "receipt_id" in entry
            and "receipt_hash" in entry
            and "previous_hash" in entry
            and isinstance(entry.get("sequence"), int)
        )
    )


# ── Verify ───────────────────────────────────────────────────────


@dataclass
class GapRecord:
    index: int
    line_no: int
    gap_class: GapClass
    expected_prev: str | None
    got_prev: str | None
    seq: Any = None
    detail: str = ""
    # Structured cause so a witness can separate an out-of-band append (a
    # receipt assembled without append_receipt) from evidence that sealed
    # history was rewritten. None = no distinct cause established.
    mechanism: str | None = None
    # GOV-02: set when a chain annotation explains this divergence.
    explained_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "line_no": self.line_no,
            "gap_class": str(self.gap_class),
            "expected_prev": (str(self.expected_prev)[:64] if self.expected_prev else None),
            "got": (str(self.got_prev)[:64] if self.got_prev else None),
            "seq": self.seq,
            "detail": self.detail,
            "mechanism": self.mechanism,
            "explained_by": self.explained_by,
        }


@dataclass
class VerifyResult:
    verified: bool
    status: VerifyStatus
    entries: int
    corrupt_lines: int
    gaps: list[GapRecord] = field(default_factory=list)
    head_seq: Any = None
    head_hash: str | None = None
    ledger_path: str = ""
    canonical_entries: int = 0
    historical_entries: int = 0
    failure_classes: dict[str, int] = field(default_factory=dict)
    # VAULT999-SIG (G1) auditor summary
    signed_entries: int = 0
    signed_unverifiable: int = 0
    unsigned_after_cutover: int = 0
    cutover_seq: Any = None
    sig_enforce: bool = False
    # P0-1 epoch attestation
    epoch: dict[str, Any] | None = None
    # GOV-02 (F13 2026-09-12): annotation-explained divergences — recorded
    # separately from blocking gaps; visible, never silent.
    explained_gaps: list[GapRecord] = field(default_factory=list)
    annotations_loaded: int = 0
    # P0-B: distinguish VERIFIED / FAIL / UNVERIFIABLE / PARTIAL + post-canonical drift + cache lag
    verification_state: str = "VERIFIED"
    post_canonical_noncanonical: int = 0
    derived_head_stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "verification_state": self.verification_state,
            "status": str(self.status),
            "entries": self.entries,
            "corrupt_lines": self.corrupt_lines,
            "gaps": [g.to_dict() for g in self.gaps[:100]],
            "gap_count": len(self.gaps),
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
            "ledger_path": self.ledger_path,
            "canonical_entries": self.canonical_entries,
            "historical_entries": self.historical_entries,
            "post_canonical_noncanonical": self.post_canonical_noncanonical,
            "derived_head_stale": self.derived_head_stale,
            "failure_classes": self.failure_classes,
            # F-004: never claim green when gaps exist
            "chain_verified": self.verified,
            # VAULT999-SIG
            "sig_epoch": SIG_EPOCH_ID,
            "signed_entries": self.signed_entries,
            "signed_unverifiable": self.signed_unverifiable,
            "unsigned_after_cutover": self.unsigned_after_cutover,
            "cutover_seq": self.cutover_seq,
            "sig_enforce": self.sig_enforce,
            # P0-1: epoch scope info when status=epoch-clean
            "epoch": self.epoch,
            # GOV-02: annotation consumption
            "gaps_explained": len(self.explained_gaps),
            "explained_gaps": [g.to_dict() for g in self.explained_gaps[:50]],
            "annotations_loaded": self.annotations_loaded,
        }


def verify_chain(
    vault_dir: Path | str | None = None,
    *,
    scope: str = "full",
    trusted_checkpoint: dict[str, Any] | None = None,
    require_sig_verification: bool = False,
) -> VerifyResult:
    """Walk seal_chain.jsonl; classify every discontinuity (never silent).

    scope:
      - full: entire file including historical (production truth)
      - canonical: only F-004 envelope entries (forward chain integrity)
    """
    p = paths_for(vault_dir)
    if not p.chain.exists():
        return VerifyResult(
            verified=False,  # empty genesis is NOT verified
            verification_state="UNVERIFIABLE",
            status=VerifyStatus.NO_CHAIN,
            entries=0,
            corrupt_lines=0,
            ledger_path=str(p.chain),
            failure_classes={GapClass.EMPTY_OK: 1},
            gaps=[
                GapRecord(
                    index=0,
                    line_no=0,
                    gap_class=GapClass.EMPTY_OK,
                    expected_prev=None,
                    got_prev=None,
                    detail="EMPTY_CHAIN: vault file does not exist — integrity cannot be asserted on empty chain",
                )
            ],
        )

    lines = parse_chain_lines(p.chain)
    # GOV-02: read-only explain layer — annotations never mutate the chain.
    _annotations = load_chain_annotations(p.vault_dir)
    _ann_loaded = len(_annotations)
    explained: list[GapRecord] = []
    gaps: list[GapRecord] = []
    classes: dict[str, int] = {}
    prev_hash: str | None = None
    prev_was_canonical = False
    entries = 0
    corrupt = 0
    canonical_n = 0
    historical_n = 0
    seen_ids: set[str] = set()
    seen_seqs: set[Any] = set()
    last_entry: dict[str, Any] | None = None
    last_any_entry: dict[str, Any] | None = None
    seen_canonical = False
    post_canonical_noncanonical = 0
    seq_to_hashes: dict[int, list[str]] = {}
    parseable_index = -1
    scope_canonical = scope == "canonical"
    # P0-1: all entry hashes (anchor presence check for epoch attestation)
    all_entry_hashes: set[str | None] = set()
    # VAULT999-SIG (G1) walk state
    _sig_key = _vault_hmac_key()
    _sig_enforce_on = _sig_enforce()
    signed_ok = 0
    signed_unverifiable = 0
    signed_seqs: list[int] = []
    unsigned_records: list[tuple[int, int, Any]] = []

    for pl in lines:
        if pl.corrupt or pl.entry is None:
            corrupt += 1
            if scope_canonical:
                # corrupt lines outside canonical scope do not fail canonical verify
                continue
            gc = GapClass.HISTORICAL_CORRUPT_LINE
            classes[gc] = classes.get(gc, 0) + 1
            gaps.append(
                GapRecord(
                    index=parseable_index + 1,
                    line_no=pl.line_no,
                    gap_class=gc,
                    expected_prev=prev_hash,
                    got_prev=None,
                    detail=pl.corrupt_reason or "corrupt",
                )
            )
            continue

        entry = pl.entry
        canon = is_canonical_entry(entry)
        last_any_entry = entry
        if canon:
            seen_canonical = True
        elif seen_canonical:
            post_canonical_noncanonical += 1

        if scope_canonical and not canon:
            historical_n += 1
            continue

        parseable_index += 1
        entries += 1
        last_entry = entry
        if canon:
            canonical_n += 1
        else:
            historical_n += 1

        this_h = entry_this_hash(entry)
        prev_h = entry_prev_hash(entry)
        seq = entry_sequence(entry)
        if isinstance(seq, int) and not isinstance(seq, bool) and this_h:
            seq_to_hashes.setdefault(seq, []).append(this_h)
        rid = (
            entry.get("receipt_id")
            or entry.get("id")
            or entry.get("decision_reference")
            or entry.get("operation_id")
        )
        if this_h:
            all_entry_hashes.add(this_h)

        # First canonical entry after historical: prev may be genesis (epoch open) — allowed
        if (
            scope_canonical
            and prev_hash is None
            and prev_h
            and str(prev_h).lower()
            in (
                "genesis",
                GENESIS_PREV_HASH,
            )
        ):
            # epoch open — not a gap
            pass
        # Duplicate receipt_id — always a real defect
        elif rid and rid in seen_ids:
            gc = GapClass.DUPLICATE_RECEIPT
            classes[gc] = classes.get(gc, 0) + 1
            gaps.append(
                GapRecord(
                    index=parseable_index,
                    line_no=pl.line_no,
                    gap_class=gc,
                    expected_prev=prev_hash,
                    got_prev=prev_h,
                    seq=seq,
                    detail=f"duplicate receipt_id={rid}",
                )
            )
        if rid:
            seen_ids.add(str(rid))

        # Sequence collision: only within CANONICAL epoch.
        # Historical writers reused 1..N across epochs — that is EPOCH_RESET noise, not live collision.
        if isinstance(seq, int) and canon and seq in seen_seqs:
            gc = GapClass.SEQUENCE_COLLISION
            classes[gc] = classes.get(gc, 0) + 1
            gaps.append(
                GapRecord(
                    index=parseable_index,
                    line_no=pl.line_no,
                    gap_class=gc,
                    expected_prev=prev_hash,
                    got_prev=prev_h,
                    seq=seq,
                    detail=f"duplicate sequence={seq}",
                )
            )
        if isinstance(seq, int) and canon:
            seen_seqs.add(seq)

        # Epoch reset: prev_hash claims genesis mid-chain
        if (
            prev_hash is not None
            and prev_h
            and str(prev_h).lower() in ("genesis", GENESIS_PREV_HASH)
        ):
            # First entry of canonical scope after historical may open with genesis — OK
            if scope_canonical and not prev_was_canonical:
                pass
            else:
                gc = GapClass.EPOCH_RESET if canon else GapClass.HISTORICAL_LINK_GAP
                classes[gc] = classes.get(gc, 0) + 1
                gaps.append(
                    GapRecord(
                        index=parseable_index,
                        line_no=pl.line_no,
                        gap_class=gc,
                        expected_prev=prev_hash,
                        got_prev=prev_h,
                        seq=seq,
                        detail="prev_hash=genesis after non-empty chain",
                    )
                )
        # Chain break: prev_hash does not match previous this_hash
        elif prev_hash is not None and prev_h and not hashes_equal(prev_h, prev_hash):
            # V999-GR-001/002/003 (migrated 2026-09-12, F13 "migrat ke anotasi"):
            # the three hardcoded grandfather skips that used to live here were
            # MOVED into seal_chain_annotations.jsonl as annotation records
            # GOV02-V999-GR-001/002/003. Divergences are now classified,
            # recorded as explained_gaps (visible, never silent), and consumed
            # by the annotation matcher at the gap-append site below — instead
            # of being silently skipped in code.
            if canon and prev_was_canonical:
                gc = GapClass.CHAIN_BREAK
            elif scope_canonical and canon and prev_hash is not None:
                # first link from historical tail into canonical — if not matching, epoch open
                if str(prev_h).lower() in ("genesis", GENESIS_PREV_HASH):
                    gc = None  # type: ignore[assignment]
                else:
                    gc = GapClass.CHAIN_BREAK
            else:
                gc = GapClass.HISTORICAL_LINK_GAP
            if gc is not None:
                _ann = _annotation_matches(
                    _annotations,
                    line_no=pl.line_no,
                    gap_class=gc,
                    expected_prev=prev_hash,
                    got_prev=prev_h,
                )
                if _ann is not None:
                    # GOV-02: explained divergence — recorded, visible, never
                    # silent, and never a rewrite of the chain.
                    explained.append(
                        GapRecord(
                            index=parseable_index,
                            line_no=pl.line_no,
                            gap_class=gc,
                            expected_prev=prev_hash,
                            got_prev=prev_h,
                            seq=seq,
                            detail=(
                                "explained by annotation "
                                f"{_ann.get('annotation_id', '?')} "
                                f"({_ann.get('annotation_class', '?')})"
                            ),
                            explained_by=str(_ann.get("annotation_id") or "annotation"),
                        )
                    )
                else:
                    classes[gc] = classes.get(gc, 0) + 1
                    gaps.append(
                        GapRecord(
                            index=parseable_index,
                            line_no=pl.line_no,
                            gap_class=gc,
                            expected_prev=prev_hash,
                            got_prev=prev_h,
                            seq=seq,
                            detail="prev_hash != prior this_hash",
                        )
                    )
        elif prev_hash is not None and not prev_h and not this_h:
            if not scope_canonical:
                gc = GapClass.HISTORICAL_MISSING_FIELDS
                classes[gc] = classes.get(gc, 0) + 1
                gaps.append(
                    GapRecord(
                        index=parseable_index,
                        line_no=pl.line_no,
                        gap_class=gc,
                        expected_prev=prev_hash,
                        got_prev=None,
                        seq=seq,
                        detail="missing prev_hash and this_hash",
                    )
                )

        # P0-VAULT999-INTEGRITY (2026-08-11): A canonical entry that lacks
        # the foundational identity fields (id, timestamp, actor_id) is
        # structurally present but forensically meaningless. Per Claude
        # external report: "VAULT999 integrity check is BLIND to null
        # entries" — this check was previously a silent false positive
        # because line 500's duplicate-receipt-id check is skipped when
        # rid is None. Now flagged as CANONICAL_MISSING_FIELDS.
        if canon:
            _missing: list[str] = []
            if not (
                entry.get("id")
                or entry.get("receipt_id")
                or entry.get("decision_reference")
                or entry.get("operation_id")
            ):
                _missing.append("id/receipt_id")
            if not entry.get("timestamp") and not entry.get("timestamp_iso"):
                _missing.append("timestamp")
            if not entry.get("actor_id"):
                _missing.append("actor_id")
            if _missing:
                gc = GapClass.CANONICAL_MISSING_FIELDS
                classes[gc] = classes.get(gc, 0) + 1
                gaps.append(
                    GapRecord(
                        index=parseable_index,
                        line_no=pl.line_no,
                        gap_class=gc,
                        expected_prev=prev_hash,
                        got_prev=prev_h,
                        seq=seq,
                        detail=f"canonical entry missing fields: {','.join(_missing)}",
                    )
                )

        # Canonical: recompute receipt_hash when body fields present
        if (
            canon
            and entry.get("receipt_hash")
            and all(k in entry for k in ("sequence", "previous_hash", "timestamp", "actor_id"))
        ):
            expected = compute_receipt_hash(entry)
            if not hashes_equal(expected, entry.get("receipt_hash")):
                gc = GapClass.HASH_MISMATCH
                classes[gc] = classes.get(gc, 0) + 1
                # Name the mechanism when the record shows the one ordering
                # that can never re-verify: an operation_id copied from the
                # digest, which is only possible if the digest was computed
                # before operation_id was set — i.e. the envelope was
                # assembled outside append_receipt. This separates an
                # out-of-band write from evidence that history was altered.
                _rh = str(entry.get("receipt_hash") or "")
                _rh_bare = _rh[7:] if _rh.startswith("sha256:") else _rh
                _op = str(entry.get("operation_id") or "")
                _mech = None
                if _op and _rh_bare.startswith(_op):
                    _mech = "OUT_OF_BAND_APPEND"
                gaps.append(
                    GapRecord(
                        index=parseable_index,
                        line_no=pl.line_no,
                        gap_class=gc,
                        expected_prev=expected,
                        got_prev=entry.get("receipt_hash"),
                        seq=seq,
                        mechanism=_mech,
                        detail=(
                            "recomputed receipt_hash mismatch"
                            + (
                                " | operation_id is a prefix of its own "
                                "receipt_hash (digest predates the field)"
                                if _mech
                                else ""
                            )
                        ),
                    )
                )

        # ── VAULT999-SIG (G1): signature check + cutover tracking ──────
        if canon:
            _sig = str(entry.get("signature") or "")
            _skid = str(entry.get("sig_key_id") or "")
            if _skid:
                if _skid != SIG_KEY_ID:
                    gc = GapClass.WRONG_KEY
                    classes[gc] = classes.get(gc, 0) + 1
                    gaps.append(
                        GapRecord(
                            index=parseable_index,
                            line_no=pl.line_no,
                            gap_class=gc,
                            expected_prev=None,
                            got_prev=_skid,
                            seq=seq,
                            detail=f"unknown sig_key_id '{_skid}' (expected '{SIG_KEY_ID}')",
                        )
                    )
                elif _sig_key is not None:
                    if _verify_receipt_signature(
                        str(entry.get("receipt_hash") or ""), _sig, _sig_key
                    ):
                        signed_ok += 1
                    else:
                        gc = GapClass.SIGNATURE_FAIL
                        classes[gc] = classes.get(gc, 0) + 1
                        gaps.append(
                            GapRecord(
                                index=parseable_index,
                                line_no=pl.line_no,
                                gap_class=gc,
                                expected_prev=None,
                                got_prev=_sig[: len(SIG_PREFIX) + 12],
                                seq=seq,
                                detail="HMAC-SHA256 signature mismatch on receipt_hash",
                            )
                        )
                else:
                    # Signed entry but no key available to this verifier —
                    # auditor must supply the key (see tools/audit_verify.py).
                    signed_unverifiable += 1
                if isinstance(seq, int):
                    signed_seqs.append(seq)
            else:
                unsigned_records.append((parseable_index, pl.line_no, seq))

        if this_h:
            prev_hash = this_h
            prev_was_canonical = canon

    head_seq = entry_sequence(last_entry) if last_entry else None
    head_hash = entry_this_hash(last_entry) if last_entry else None

    # ── VAULT999-SIG cutover analysis ─────────────────────────────────
    # Cutover = lowest sequence among signed canonical entries. Canonical
    # entries AFTER that point must be signed: unsigned → SIGNATURE_FAIL in
    # enforce mode (chain red), counted (green-preserving) in warn mode.
    cutover_seq = min(signed_seqs) if signed_seqs else None
    unsigned_after_cutover = 0
    if cutover_seq is not None:
        for _idx, _lno, _seq in unsigned_records:
            _post = isinstance(_seq, int) and _seq > cutover_seq
            if _post and _sig_enforce_on:
                gc = GapClass.SIGNATURE_FAIL
                classes[gc] = classes.get(gc, 0) + 1
                gaps.append(
                    GapRecord(
                        index=_idx,
                        line_no=_lno,
                        gap_class=gc,
                        expected_prev=None,
                        got_prev=None,
                        seq=_seq,
                        detail=(
                            f"unsigned canonical entry after {SIG_EPOCH_ID} "
                            f"cutover (seq {cutover_seq}) in enforce mode"
                        ),
                    )
                )
            elif _post:
                unsigned_after_cutover += 1

    # ── GOV-02 post-pass: annotation consumption for gap-creation sites that
    # do not route through the chain-break branch (corrupt lines, epoch
    # reset, missing fields, future sites). Same matcher, same precision —
    # class + line (+ hash pair for link family). Never a blanket skip.
    if _annotations:
        _still_gaps: list[GapRecord] = []
        for g in gaps:
            _ann = None
            if g.gap_class in _ANNOTATION_CONSUMABLE_CLASSES:
                _ann = _annotation_matches(
                    _annotations,
                    line_no=g.line_no,
                    gap_class=g.gap_class,
                    expected_prev=g.expected_prev,
                    got_prev=g.got_prev,
                )
            if _ann is not None:
                g.explained_by = str(_ann.get("annotation_id") or "annotation")
                g.detail = f"{g.detail} | explained by annotation {g.explained_by}"
                explained.append(g)
                _k = str(g.gap_class)
                if classes.get(_k):
                    classes[_k] -= 1
                    if classes[_k] <= 0:
                        classes.pop(_k, None)
            else:
                _still_gaps.append(g)
        gaps = _still_gaps

    # Empty verification scope must NEVER return verified=True (0 entries inspected)
    if entries == 0:
        return VerifyResult(
            verified=False,
            verification_state="UNVERIFIABLE",
            status=VerifyStatus.NO_CHAIN,
            entries=0,
            corrupt_lines=0 if scope_canonical else corrupt,
            ledger_path=str(p.chain),
            failure_classes={GapClass.EMPTY_OK: 1} if corrupt == 0 or scope_canonical else classes,
            gaps=gaps,
            canonical_entries=canonical_n,
            historical_entries=historical_n,
            post_canonical_noncanonical=post_canonical_noncanonical,
        )

    if trusted_checkpoint is not None:
        cp_seq = trusted_checkpoint.get("seq")
        cp_hash = normalize_hash(trusted_checkpoint.get("hash"))
        cp_candidates = seq_to_hashes.get(cp_seq, []) if isinstance(cp_seq, int) else []
        if not cp_hash or not any(hashes_equal(h, cp_hash) for h in cp_candidates):
            gc = GapClass.CHECKPOINT_MISMATCH
            classes[gc] = classes.get(gc, 0) + 1
            gaps.append(
                GapRecord(
                    index=parseable_index + 1,
                    line_no=0,
                    gap_class=gc,
                    expected_prev=cp_hash,
                    got_prev=cp_candidates[0] if cp_candidates else None,
                    seq=cp_seq,
                    detail=f"trusted checkpoint mismatch or missing at seq={cp_seq}",
                )
            )

    derived_head_stale = False
    if p.head.exists() and last_any_entry is not None:
        try:
            _cached = json.loads(p.head.read_text(encoding="utf-8"))
            if isinstance(_cached, dict):
                _c_hash = normalize_hash(_cached.get("hash") or _cached.get("receipt_hash"))
                _t_hash = entry_this_hash(last_any_entry)
                _c_seq = _cached.get("seq")
                _t_seq = entry_sequence(last_any_entry)
                if (_c_hash and _t_hash and not hashes_equal(_c_hash, _t_hash)) or (
                    isinstance(_c_seq, int) and isinstance(_t_seq, int) and _c_seq != _t_seq
                ):
                    derived_head_stale = True
        except Exception:
            pass

    # Green only if zero gaps and at least one entry
    verified = len(gaps) == 0 and entries > 0

    status = (
        VerifyStatus.VERIFIED
        if verified
        else (VerifyStatus.GAPS_FOUND if gaps else VerifyStatus.ERROR)
    )

    # ── P0-1 (888 audit 2026-09-05): epoch-clean scoping ─────────────
    # Only when NOT otherwise verified: a valid attestation that binds every
    # gap to pre-epoch history upgrades the result to epoch-clean. F-004
    # preserved — verified=True here is explicitly epoch-scoped (epoch dict
    # present), never a genesis-to-head claim.
    epoch_info: dict[str, Any] | None = None
    if gaps and entries > 0:
        epoch_info = _maybe_epoch_clean(p.vault_dir, gaps, all_entry_hashes)
        if epoch_info is not None:
            return VerifyResult(
                verified=True,
                verification_state="PARTIAL",
                status=VerifyStatus.EPOCH_CLEAN,
                entries=entries,
                corrupt_lines=0 if scope_canonical else corrupt,
                gaps=gaps,
                head_seq=head_seq,
                head_hash=head_hash,
                ledger_path=str(p.chain),
                canonical_entries=canonical_n,
                historical_entries=historical_n,
                post_canonical_noncanonical=post_canonical_noncanonical,
                derived_head_stale=derived_head_stale,
                failure_classes=classes,
                signed_entries=signed_ok,
                signed_unverifiable=signed_unverifiable,
                unsigned_after_cutover=unsigned_after_cutover,
                cutover_seq=cutover_seq,
                sig_enforce=_sig_enforce_on,
                epoch=epoch_info,
                explained_gaps=explained,
                annotations_loaded=_ann_loaded,
            )

    if gaps:
        verification_state = "FAIL"
    elif signed_unverifiable > 0 and signed_ok == 0:
        verification_state = "UNVERIFIABLE"
        if require_sig_verification:
            verified = False
            status = VerifyStatus.ERROR
    elif post_canonical_noncanonical > 0:
        verification_state = "PARTIAL"
    elif verified:
        verification_state = "VERIFIED"
    else:
        verification_state = "FAIL"

    return VerifyResult(
        verified=verified,
        verification_state=verification_state,
        status=status,
        entries=entries,
        corrupt_lines=0 if scope_canonical else corrupt,
        gaps=gaps,
        head_seq=head_seq,
        head_hash=head_hash,
        ledger_path=str(p.chain),
        explained_gaps=explained,
        annotations_loaded=_ann_loaded,
        canonical_entries=canonical_n,
        historical_entries=historical_n,
        post_canonical_noncanonical=post_canonical_noncanonical,
        derived_head_stale=derived_head_stale,
        failure_classes=classes,
        # VAULT999-SIG (G1)
        signed_entries=signed_ok,
        signed_unverifiable=signed_unverifiable,
        unsigned_after_cutover=unsigned_after_cutover,
        cutover_seq=cutover_seq,
        sig_enforce=_sig_enforce_on,
    )


# ── P0-1: Epoch-boundary attestation (888 audit 2026-09-05) ─────────
#
# The strong sovereignty claim is continuity from a provable point forward,
# never a fabricated genesis-to-head story. Historical gaps stay classified
# and HMAC-bound in EPOCH_ATTESTATION.json; the chain keeps growing and the
# anchor hash stays valid inside it. Any NEW gap at/after epoch start, any
# drift in the bound gap set, or any tampering with the attestation itself
# → status falls back to gaps-found (F-004 preserved).

ATTESTATION_FILENAME = "EPOCH_ATTESTATION.json"
_ATTEST_HMAC_PREFIX = "vhmac:"


def _attestation_gap_digest(gaps: list[GapRecord]) -> str:
    fps = sorted(f"{g.line_no}|{g.gap_class}" for g in gaps)
    return hashlib.sha256("\n".join(fps).encode("utf-8")).hexdigest()


def _attestation_hmac(doc: dict[str, Any]) -> str | None:
    key = _vault_hmac_key()
    if key is None:
        return None
    body = {k: v for k, v in doc.items() if k != "attestation_hmac"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return (
        _ATTEST_HMAC_PREFIX + hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    )


def build_epoch_attestation(
    vault_dir: Path | str | None = None,
    authority: str = "F13 sovereign directive 2026-09-05 (888 audit P0-1)",
) -> dict[str, Any] | None:
    """Classify + HMAC-bind current historical gaps into an epoch attestation.

    Returns None when there is nothing to attest (chain already gapless).
    Never mutates the chain (F1: gaps are classified, never rewritten).
    """
    res = verify_chain(vault_dir, scope="full")
    if not res.gaps:
        return None
    epoch_start = max((g.line_no or 0) for g in res.gaps) + 1
    doc: dict[str, Any] = {
        "attestation_type": "EPOCH_BOUNDARY_ATTESTATION",
        "authority": authority,
        "sealed_at": datetime.now(UTC).isoformat(),
        "epoch_start_line_no": epoch_start,
        "historical_gap_count": len(res.gaps),
        "historical_gap_digest": _attestation_gap_digest(res.gaps),
        "gap_class_summary": res.failure_classes,
        "anchor_hash": res.head_hash,
        "claim": (
            "Continuity asserted from epoch_start_line_no to anchor_hash; historical "
            "gaps classified and bound, never rewritten (F1). New gaps at/after epoch "
            "start, drift in the bound set, or tampering invalidate this attestation."
        ),
    }
    sig = _attestation_hmac(doc)
    if sig is None:
        doc["attestation_hmac"] = None
        doc["hmac_note"] = "vault hmac key unavailable — attestation UNBOUND, verifier will reject"
    else:
        doc["attestation_hmac"] = sig
    p = paths_for(vault_dir)
    p.vault_dir.mkdir(parents=True, exist_ok=True)
    (p.vault_dir / ATTESTATION_FILENAME).write_text(
        json.dumps(doc, indent=1, ensure_ascii=False, default=str), encoding="utf-8"
    )
    return doc


def _validate_epoch_attestation(
    att: Any,
    gaps: list[GapRecord],
    anchor_hashes: set[str | None],
) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(att, dict):
        return False, "attestation not an object", {}
    sig = att.get("attestation_hmac")
    if not isinstance(sig, str) or not sig.startswith(_ATTEST_HMAC_PREFIX):
        return False, "attestation hmac missing/unbound", {}
    expected = _attestation_hmac(att)
    if expected is None or not hmac.compare_digest(sig, expected):
        return False, "attestation hmac mismatch (tampered)", {}
    epoch_start = att.get("epoch_start_line_no")
    if not isinstance(epoch_start, int) or epoch_start <= 0:
        return False, "bad epoch_start_line_no", {}
    hist = [g for g in gaps if (g.line_no or 0) < epoch_start]
    if len(hist) != att.get("historical_gap_count"):
        return False, "historical gap count drift since attestation", {}
    if _attestation_gap_digest(hist) != att.get("historical_gap_digest"):
        return False, "historical gap digest drift since attestation", {}
    if any((g.line_no or 0) >= epoch_start for g in gaps):
        return False, "new gap exists at/after epoch start", {}
    anchor = normalize_hash(att.get("anchor_hash"))
    if not anchor or anchor not in {normalize_hash(h) for h in anchor_hashes if h}:
        return False, "anchor hash not present in chain", {}
    epoch = {
        "epoch_start_line_no": epoch_start,
        "historical_gap_count": len(hist),
        "anchor_hash": att.get("anchor_hash"),
        "attested_at": att.get("sealed_at"),
        "authority": att.get("authority"),
        "scope": "continuity epoch_start→head; historical gaps classified+bound",
    }
    return True, "ok", epoch


def _maybe_epoch_clean(
    vault_dir: Path,
    gaps: list[GapRecord],
    anchor_hashes: set[str | None],
) -> dict[str, Any] | None:
    """Return epoch info dict if a valid attestation scopes all gaps to history."""
    att_path = vault_dir / ATTESTATION_FILENAME
    if not att_path.is_file():
        return None
    try:
        att = json.loads(att_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ok, _reason, epoch = _validate_epoch_attestation(att, gaps, anchor_hashes)
    return epoch if ok else None


# ── Replay ───────────────────────────────────────────────────────


@dataclass
class ReplayResult:
    status: str
    entries: int
    returned: int
    skipped_corrupt: int
    head_seq: Any
    head_hash: str | None
    replay: list[dict[str, Any]]
    final_state_hash: str | None
    ledger_path: str
    gaps_declared: int
    boundary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "entries": self.entries,
            "returned": self.returned,
            "skipped_corrupt": self.skipped_corrupt,
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
            "replay": self.replay,
            "final_state_hash": self.final_state_hash,
            "ledger_path": self.ledger_path,
            "gaps_declared": self.gaps_declared,
            "boundary": self.boundary,
            "replay_verified": self.status in ("available", "partial"),
        }


def replay_chain(
    vault_dir: Path | str | None = None,
    *,
    limit: int = 50,
    from_seq: int | None = None,
) -> ReplayResult:
    """Deterministic replay: ordered accepted receipts → final head/state.

    Corrupt lines are skipped with count declared (never silent).
    """
    p = paths_for(vault_dir)
    limit = max(1, min(int(limit), 500))
    if not p.chain.exists():
        return ReplayResult(
            status="no-chain",
            entries=0,
            returned=0,
            skipped_corrupt=0,
            head_seq=None,
            head_hash=None,
            replay=[],
            final_state_hash=None,
            ledger_path=str(p.chain),
            gaps_declared=0,
            boundary="empty-genesis",
        )

    lines = parse_chain_lines(p.chain)
    accepted: list[dict[str, Any]] = []
    skipped = 0
    state = hashlib.sha256(b"VAULT999-GENESIS")

    for pl in lines:
        if pl.corrupt or pl.entry is None:
            skipped += 1
            continue
        entry = pl.entry
        seq = entry_sequence(entry)
        if from_seq is not None and isinstance(seq, int) and seq < from_seq:
            continue
        accepted.append(entry)
        # cumulative state = H(state || this_hash || line_no)
        th = entry_this_hash(entry) or ""
        state.update(f"{pl.line_no}:{th}".encode())

    final = "sha256:" + state.hexdigest()
    tail = accepted[-limit:]
    head = accepted[-1] if accepted else None

    # If verify finds gaps, status is partial not green-silent
    v = verify_chain(vault_dir)
    status = "available" if v.verified or (accepted and not v.gaps) else "partial"
    if not accepted and skipped:
        status = "partial"
        boundary = "all-corrupt-or-empty"
    elif not accepted:
        status = "no-chain"
        boundary = "empty-genesis"
    else:
        boundary = None if v.verified else "gaps-declared"

    return ReplayResult(
        status=status,
        entries=len(accepted),
        returned=len(tail),
        skipped_corrupt=skipped,
        head_seq=entry_sequence(head) if head else None,
        head_hash=entry_this_hash(head) if head else None,
        replay=tail,
        final_state_hash=final if accepted else None,
        ledger_path=str(p.chain),
        gaps_declared=len(v.gaps),
        boundary=boundary,
    )


# ── Head (derived) ───────────────────────────────────────────────


def derive_head(vault_dir: Path | str | None = None) -> dict[str, Any]:
    """Head is derived from chain tail — never an independent freestyle seal.

    Prefers the last CANONICAL entry (F-004 envelope) for actor/timestamp/verdict metadata.
    Falls back to last non-corrupt entry if no canonical entries exist.
    Hash is the chain-level hash from verify_chain(canonical scope).
    Sequence is the count of canonical entries.
    """
    p = paths_for(vault_dir)
    lines = parse_chain_lines(p.chain) if p.chain.exists() else []

    # Find last canonical entry first, fall back to last non-corrupt
    last_canon: dict[str, Any] | None = None
    last_entry: dict[str, Any] | None = None
    for pl in reversed(lines):
        if pl.corrupt or pl.entry is None:
            continue
        if last_entry is None:
            last_entry = pl.entry
        if is_canonical_entry(pl.entry):
            last_canon = pl.entry
            break

    # Use canonical if available, otherwise raw tail
    last = last_canon if last_canon is not None else last_entry

    # Count entries
    total_entries = sum(1 for pl in lines if not pl.corrupt and pl.entry is not None)
    canonical_entries = sum(
        1
        for pl in lines
        if not pl.corrupt and pl.entry is not None and is_canonical_entry(pl.entry)
    )

    # Derive chain-level hash from verify — matches /999/verify endpoint
    try:
        vr = verify_chain(vault_dir, scope="canonical")
        chain_hash = vr.head_hash
    except Exception:
        chain_hash = None

    if last is None:
        head = {
            "seq": 0,
            "hash": GENESIS_PREV_HASH,
            "status": "genesis",
            "derived": True,
            "canonical_entries": 0,
            "historical_entries": total_entries,
        }
    else:
        entry_hash = entry_this_hash(last)
        # Prefer chain-verified hash over single-entry hash
        effective_hash = chain_hash or entry_hash or GENESIS_PREV_HASH
        # Use canonical count for seq — monotonic, integer, externally verifiable
        effective_seq = canonical_entries if canonical_entries > 0 else entry_sequence(last)
        head = {
            "seq": effective_seq,
            "hash": effective_hash,
            "receipt_hash": entry_hash,
            "receipt_id": last.get("receipt_id") or last.get("id"),
            "actor": last.get("actor_id") or last.get("actor"),
            "timestamp": last.get("timestamp") or last.get("epoch"),
            "epoch_id": last.get("epoch_id"),
            "verdict": last.get("verdict", "SEAL"),
            "derived": True,
            "source": "chain_tail",
            "canonical_entries": canonical_entries,
            "historical_entries": total_entries,
        }

    # PURE READ (staged 2026-11-27, awaiting 888): derive_head no longer writes.
    # A read path must never mutate the vault. The cache is written only by
    # write_head_cache(), which append_receipt calls explicitly.
    return head


def head_state(vault_dir: Path | str | None = None) -> dict[str, Any]:
    """Read-time head truth — derived from chain bytes, zero side effects.

    Canonical consumers must call this instead of reading seal_chain_head.json.
    `seq` is NOT an ordering key across epochs (measured 2026-11-27: 330 rows
    carry 116 distinct seq values, max 9923, tail 49); use `epoch_seq` scoped to
    `epoch_id`, and treat `line_count` + `tail_hash` as the durable coordinates.
    """
    p = paths_for(vault_dir)
    if not p.chain.exists():
        return {
            "status": "no-chain",
            "line_count": 0,
            "byte_size": 0,
            "tail_hash": None,
            "epoch_id": None,
            "epoch_seq": None,
            "seq_semantics": "n/a",
            "ledger_path": str(p.chain),
        }
    lines = parse_chain_lines(p.chain)
    entries = [pl for pl in lines if not pl.corrupt and pl.entry is not None]
    last = entries[-1].entry if entries else None
    epoch_id = (last or {}).get("epoch_id") or (last or {}).get("epoch")
    epoch_rows = [
        pl.entry
        for pl in entries
        if ((pl.entry or {}).get("epoch_id") or (pl.entry or {}).get("epoch")) == epoch_id
        and isinstance(entry_sequence(pl.entry), int)
    ]
    epoch_seq = max((entry_sequence(e) for e in epoch_rows), default=None)
    return {
        "status": "ok",
        "line_count": len(lines),
        "entry_count": len(entries),
        "byte_size": p.chain.stat().st_size,
        "tail_hash": entry_this_hash(last) if last else None,
        "tail_receipt_hash": (last or {}).get("receipt_hash"),
        "tail_seq_raw": entry_sequence(last) if last else None,
        "epoch_id": epoch_id,
        "epoch_seq": epoch_seq,
        "seq_semantics": "epoch-local only; never order across epochs",
        "corrupt_lines": sum(1 for pl in lines if pl.corrupt),
        "derived_at": _now_iso(),
        "source": "chain_bytes",
        "ledger_path": str(p.chain),
    }


def write_head_cache(vault_dir: Path | str | None = None) -> dict[str, Any]:
    """Persist the derived head as an OPTIONAL cache. Single writer, explicit.

    Only append paths may call this. Readers must prefer head_state().
    The cached file is advisory: any verifier that trusts it instead of the
    chain tail will report a false rollback (measured 2026-11-27: file head
    47 entries behind the tail).
    """
    p = paths_for(vault_dir)
    # 2026-11-27: the cache must carry CHAIN-TAIL truth, not canonical-scope
    # truth. derive_head() reports the last F-004 envelope (2026-11-17), which
    # ignored the 49 newer a2a-JSONL rows. head_state() reads the raw tail.
    head = derive_head(vault_dir)
    st = head_state(vault_dir)
    canonical = {"seq": head.get("seq"), "hash": head.get("hash")}
    # legacy-compatible keys carry TAIL truth
    head["seq"] = st.get("tail_seq_raw")
    head["hash"] = st.get("tail_hash") or head.get("hash")
    head["receipt_hash"] = st.get("tail_receipt_hash") or head.get("receipt_hash")
    head["scope"] = "chain_tail"
    head["line_count"] = st.get("line_count")
    head["byte_size"] = st.get("byte_size")
    head["canonical_head"] = canonical
    head["cached"] = True
    head["cache_written_at"] = _now_iso()
    try:
        p.vault_dir.mkdir(parents=True, exist_ok=True)
        tmp = p.head.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(head, indent=2, default=str) + "\n", encoding="utf-8")
        tmp.replace(p.head)
    except OSError:
        pass
    return head


# ── Sequence allocator ───────────────────────────────────────────


def _read_allocator(p: VaultPaths) -> int:
    if p.allocator.exists():
        try:
            data = json.loads(p.allocator.read_text(encoding="utf-8"))
            return int(data.get("next_seq", 1))
        except Exception:
            pass
    # Bootstrap from chain max integer seq among canonical entries
    max_seq = 0
    if p.chain.exists():
        for pl in parse_chain_lines(p.chain):
            if pl.entry and is_canonical_entry(pl.entry):
                s = entry_sequence(pl.entry)
                if isinstance(s, int) and s > max_seq:
                    max_seq = s
    return max_seq + 1


def _write_allocator(p: VaultPaths, next_seq: int) -> None:
    p.allocator.write_text(
        json.dumps({"next_seq": next_seq, "updated": _now_iso()}, indent=2) + "\n",
        encoding="utf-8",
    )


# ── Append ───────────────────────────────────────────────────────


@dataclass
class AppendResult:
    ok: bool
    receipt: dict[str, Any] | None
    failure_class: str | None = None
    detail: str = ""
    idempotent: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "receipt": self.receipt,
            "receipt_id": (self.receipt or {}).get("receipt_id"),
            "sequence": (self.receipt or {}).get("sequence"),
            "failure_class": self.failure_class,
            "detail": self.detail,
            "idempotent": self.idempotent,
            "note": self.note,
        }


def append_receipt(
    *,
    actor_id: str,
    session_id: str = "",
    trace_id: str = "",
    operation_id: str = "",
    tool_name: str = "",
    input_hash: str = "",
    authority_state: str = "OBSERVE_ONLY",
    decision_reference: str = "",
    result_hash: str = "",
    reversibility: str = "REVERSIBLE",
    software_release: str = "",
    actor_verification: dict[str, Any] | None = None,
    signature: str = "",
    verdict: str = "SEAL",
    vault_dir: Path | str | None = None,
    force_prev_hash: str | None = None,
    force_sequence: int | None = None,
    idempotency_key: str = "",
) -> AppendResult:
    """Append one canonical receipt. Concurrent-safe via flock + thread lock.

    Idempotency: if idempotency_key is provided and a receipt with the same
    key already exists in the chain, the existing receipt is returned instead
    of appending a duplicate. This prevents permanent VAULT999 duplicates
    from network retries (Claude audit GAP #2).
    """
    p = paths_for(vault_dir)
    p.vault_dir.mkdir(parents=True, exist_ok=True)

    # ── Constitutional chain writer fencing (Gap 3, F13 GO 2026-11-20) ─────
    # Scope: constitutional seal_chain only. Default fenced writer = hermes
    # (+ sovereign arif / kernel arifos / 333-AGI); blocks rogue external
    # writers such as aaa-gateway and blocks any genesis reset after init.
    _allowed_raw = os.environ.get(
        "ARIFOS_VAULT_ALLOWED_WRITERS",
        "hermes,hermes-main,arif,arifos,333-AGI",
    )
    _allowed_writers = {w.strip().lower() for w in _allowed_raw.split(",") if w.strip()}
    if (actor_id or "").strip().lower() not in _allowed_writers:
        raise ValueError(
            f"WRITER_FENCED: actor_id={actor_id!r} is not authorized to append to seal_chain"
        )

    with _thread_lock, _FileLock(p.lock):
        if p.chain.exists() and p.chain.stat().st_size > 0:
            if force_prev_hash == GENESIS_PREV_HASH or force_sequence == 1:
                raise ValueError(
                    "EPOCH_RESET_FORBIDDEN: cannot reset non-empty seal_chain to seq=1 / genesis"
                )
        # Last hash from chain
        prev = GENESIS_PREV_HASH
        if p.chain.exists():
            for pl in reversed(parse_chain_lines(p.chain)):
                if pl.entry and entry_this_hash(pl.entry):
                    prev = entry_this_hash(pl.entry) or GENESIS_PREV_HASH
                    break

        if force_prev_hash is not None:
            prev = force_prev_hash

        seq = force_sequence if force_sequence is not None else _read_allocator(p)

        # Collision check
        if force_sequence is None:
            # ensure allocator advances past any collision
            while True:
                collision = False
                if p.chain.exists():
                    for pl in parse_chain_lines(p.chain):
                        if (
                            pl.entry
                            and entry_sequence(pl.entry) == seq
                            and is_canonical_entry(pl.entry)
                        ):
                            collision = True
                            break
                if not collision:
                    break
                seq += 1

        receipt_id = f"rcpt-{uuid.uuid4().hex[:16]}"
        ts = _now_iso()
        body = {
            "sequence": seq,
            "previous_hash": prev,
            "timestamp": ts,
            "actor_id": actor_id,
            "session_id": session_id or "",
            "trace_id": trace_id or "",
            "operation_id": operation_id or receipt_id,
            "tool_name": tool_name or "",
            "input_hash": input_hash or _sha256_hex(""),
            "authority_state": authority_state,
            "decision_reference": decision_reference or "",
            "result_hash": result_hash or _sha256_hex(""),
            "reversibility": reversibility,
            "software_release": software_release or "",
            "epoch_id": CANONICAL_EPOCH_ID,
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        receipt_hash = compute_receipt_hash(body)

        # ── VAULT999-SIG (G1): authenticate the receipt ──────────────────
        # Caller-supplied `signature` values (e.g. the legacy "verified"
        # placeholder in tools.py arif_seal path) are OVERIDDEN by the real
        # HMAC whenever a vault key is configured. Zero caller changes.
        _sig_key = _vault_hmac_key()
        sig_key_id = ""
        if _sig_key is not None:
            signature = _sign_receipt_hash(receipt_hash, _sig_key)
            sig_key_id = SIG_KEY_ID
        elif _sig_enforce():
            return AppendResult(
                ok=False,
                receipt=None,
                failure_class="SIG_ENFORCE_NO_KEY",
                detail=(
                    "ARIFOS_VAULT_SIG_ENFORCE=1 but no ARIFOS_VAULT_HMAC_KEY "
                    "configured — unsigned append refused (fail-closed)"
                ),
            )
        else:
            # 2026-10-24 (F13 live order, after seq 57 rcpt-d4dbbfb195c7431a):
            # enforcement is now DEFAULT ON, so reaching here means an operator
            # explicitly opted out (ARIFOS_VAULT_SIG_ENFORCE=0). An unsigned row
            # must not carry an authentication claim it cannot substantiate:
            # seq 57 asserted actor_verified=true / method=ed25519 / key_id while
            # its signature field was empty. Caller claims are preserved as a
            # claim, never as proof.
            _claim = actor_verification
            actor_verification = {
                "actor_verified": False,
                "method": "unsigned",
            }
            if _claim:
                actor_verification["caller_claim"] = _claim

        # ── 888 F13 2026-10-21 (PATCH 4): derive the seal-signature method ──
        # from the FINAL signature — enum-typed, writer-authored, never a
        # caller claim. Old rows keep their original shape (append-only);
        # every NEW seal carries sig_method.
        if signature and signature.startswith(SIG_PREFIX):
            sig_method = "hmac-sha256"
        elif signature and signature.startswith("ed25519"):
            sig_method = "ed25519"
        elif not signature:
            sig_method = "unsigned"
        else:
            sig_method = "unknown"

        # ── Idempotency check (GAP #2 fix, 2026-08-03) ──
        if idempotency_key and p.chain.exists():
            for pl in parse_chain_lines(p.chain):
                if pl.entry and pl.entry.get("idempotency_key") == idempotency_key:
                    return AppendResult(
                        ok=True,
                        receipt=pl.entry,
                        idempotent=True,
                        note=f"Existing receipt found for idempotency_key={idempotency_key[:16]}...",
                    )

        env = ReceiptEnvelope(
            receipt_id=receipt_id,
            sequence=seq,
            previous_hash=prev,
            receipt_hash=receipt_hash,
            timestamp=ts,
            actor_id=actor_id,
            actor_verification=actor_verification
            or {"actor_verified": False, "method": "unsigned"},
            session_id=session_id or "",
            trace_id=trace_id or "",
            operation_id=operation_id or receipt_id,
            tool_name=tool_name or "",
            input_hash=body["input_hash"],
            authority_state=authority_state,
            decision_reference=decision_reference or "",
            result_hash=body["result_hash"],
            reversibility=reversibility,
            software_release=software_release or "",
            signature=signature or "",
            epoch_id=CANONICAL_EPOCH_ID,
            sig_key_id=sig_key_id,
            sig_method=sig_method,
            verdict=verdict,
            idempotency_key=idempotency_key,
        )
        wire = env.to_wire()
        wire["envelope_version"] = "f004-v1"

        # Append
        with open(p.chain, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(wire, sort_keys=True, default=str) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        if force_sequence is None:
            _write_allocator(p, seq + 1)
        # staged 2026-11-27: explicit single-writer cache refresh (was derive_head)
        write_head_cache(vault_dir)

        return AppendResult(ok=True, receipt=wire)


# ── Heads agreement (writer / verifier / replay / observatory) ───


def heads_agreement(vault_dir: Path | str | None = None) -> dict[str, Any]:
    """Compare writer head, verifier head, replay head, derived head."""
    p = paths_for(vault_dir)
    derived = derive_head(vault_dir)
    v = verify_chain(vault_dir)
    r = replay_chain(vault_dir, limit=1)

    file_head: dict[str, Any] | None = None
    if p.head.exists():
        try:
            file_head = json.loads(p.head.read_text(encoding="utf-8"))
        except Exception as exc:
            file_head = {"error": str(exc)}

    keys = {
        "derived_head": derived.get("hash") or derived.get("receipt_hash"),
        "verifier_head": v.head_hash,
        "replay_head": r.head_hash,
        "file_head": (file_head or {}).get("hash") or (file_head or {}).get("receipt_hash"),
    }
    # Normalize for equality
    norms = {k: normalize_hash(val) for k, val in keys.items()}
    non_null = [n for n in norms.values() if n and n != GENESIS_PREV_HASH]
    agree = len(set(non_null)) <= 1 if non_null else True

    return {
        "agree": agree,
        "heads": keys,
        "normalized": norms,
        "verifier_status": str(v.status),
        "replay_status": r.status,
        "gap_count": len(v.gaps),
        "ledger_path": str(p.chain),
        "canonical_entries": v.canonical_entries,
        "historical_entries": v.historical_entries,
    }


__all__ = [
    "CANONICAL_EPOCH_ID",
    "SIG_EPOCH_ID",
    "SIG_KEY_ID",
    "SIG_PREFIX",
    "GapClass",
    "VerifyStatus",
    "ReceiptEnvelope",
    "append_receipt",
    "verify_chain",
    "replay_chain",
    "derive_head",
    "head_state",
    "write_head_cache",
    "heads_agreement",
    "compute_receipt_hash",
    "paths_for",
    "build_epoch_attestation",
    "ATTESTATION_FILENAME",
]


if __name__ == "__main__":
    import argparse
    import sys as _sys

    ap = argparse.ArgumentParser(description="VAULT999 canonical chain tools (P0-1)")
    ap.add_argument("command", choices=["verify", "attest"])
    ap.add_argument("--vault-dir", default=None)
    args = ap.parse_args()

    if args.command == "verify":
        r = verify_chain(args.vault_dir, scope="full")
        d = r.to_dict()
        print(json.dumps(d, indent=1, ensure_ascii=False, default=str))
        _sys.exit(0 if d.get("chain_verified") else 1)

    if args.command == "attest":
        doc = build_epoch_attestation(args.vault_dir)
        if doc is None:
            print("nothing to attest — chain gapless")
        else:
            r = verify_chain(args.vault_dir, scope="full")
            print(
                json.dumps(
                    {
                        "attestation_written": str(
                            paths_for(args.vault_dir).vault_dir / ATTESTATION_FILENAME
                        ),
                        "epoch_start_line_no": doc.get("epoch_start_line_no"),
                        "historical_gap_count": doc.get("historical_gap_count"),
                        "post_attest_status": str(r.status),
                        "note": "post_attest_status reflects PRE-attestation verify cache; re-run verify to see epoch-clean",
                    },
                    indent=1,
                )
            )
            r2 = verify_chain(args.vault_dir, scope="full")
            print(
                "verify after attest:",
                str(r2.status),
                "| epoch:",
                json.dumps(r2.epoch, default=str) if r2.epoch else None,
            )
