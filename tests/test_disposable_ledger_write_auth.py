"""Isolated server-side write-authorization tests against a disposable tmp ledger (Section 12).

Zero production ledger writes. Zero VAULT999 writes.
Verifies:
1. Unauthenticated write rejected.
2. Read-only (OBSERVE_ONLY) identity write rejected.
3. Expired token write rejected.
4. Wrong-scope token write rejected.
5. Rejected requests leave disposable ledger byte-identical (SHA256 unchanged).
6. Valid authorised test operation writes exactly one record.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from arifosmcp.runtime.act_token import derive_verbs, mint_act, verify_act


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _disposable_write_gate(
    ledger: Path,
    *,
    token: str | None,
    required_verb: str,
    payload: dict[str, Any],
    now: float | None = None,
) -> tuple[bool, str]:
    """Fail-closed write gate backed by real arifOS ACT verification."""
    if not token:
        return False, "UNAUTHENTICATED"
    fc: list[str] = []
    claims = verify_act(token, now=now, failure_code=fc)
    if claims is None:
        return False, fc[0] if fc else "TOKEN_INVALID"
    auth = str(claims.get("auth") or "OBSERVE_ONLY").upper()
    allowed = list(claims.get("allowed") or derive_verbs(auth))
    if required_verb not in allowed:
        return False, f"INSUFFICIENT_SCOPE:{auth}"
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")
    return True, "WRITTEN"


def test_disposable_ledger_write_authorization(tmp_path: Path):
    ledger = tmp_path / "disposable_test_ledger.jsonl"
    ledger.write_text('{"id":"seed-0","note":"AUDIT-DUMMY"}\n', encoding="utf-8")
    before_hash = _sha256(ledger)

    # 1. Unauthenticated write rejected
    ok, reason = _disposable_write_gate(
        ledger,
        token=None,
        required_verb="arif_seal",
        payload={"id": "unauth-1"},
    )
    assert ok is False and reason == "UNAUTHENTICATED"
    assert _sha256(ledger) == before_hash

    # 2. Read-only (OBSERVE_ONLY) identity write rejected
    ro_tok, _ = mint_act(
        sid="sess-ro",
        actor="audit-ro",
        auth="OBSERVE_ONLY",
        av=False,
        ttl=300,
    )
    ok, reason = _disposable_write_gate(
        ledger,
        token=ro_tok,
        required_verb="arif_seal",
        payload={"id": "ro-1"},
    )
    assert ok is False and reason == "INSUFFICIENT_SCOPE:OBSERVE_ONLY"
    assert _sha256(ledger) == before_hash

    # 3. Expired token write rejected
    exp_tok, _ = mint_act(
        sid="sess-exp",
        actor="audit-writer",
        auth="SOVEREIGN",
        av=True,
        ttl=60,
    )
    ok, reason = _disposable_write_gate(
        ledger,
        token=exp_tok,
        required_verb="arif_seal",
        payload={"id": "exp-1"},
        now=time.time() + 3600,
    )
    assert ok is False
    assert "EXPIRED" in reason or "INVALID" in reason
    assert _sha256(ledger) == before_hash

    # 4. Wrong-scope token (no arif_seal verb) write rejected
    scoped_tok, _ = mint_act(
        sid="sess-scope",
        actor="audit-limited",
        auth="LIMITED_MUTATE",
        av=True,
        allowed=["arif_observe"],
        ttl=300,
    )
    ok, reason = _disposable_write_gate(
        ledger,
        token=scoped_tok,
        required_verb="arif_seal",
        payload={"id": "wrong-scope-1"},
    )
    assert ok is False and reason.startswith("INSUFFICIENT_SCOPE")
    assert _sha256(ledger) == before_hash

    # 5. Valid authorised test operation writes exactly one row
    good_tok, _ = mint_act(
        sid="sess-good",
        actor="audit-sovereign",
        auth="SOVEREIGN",
        av=True,
        allowed=["arif_seal"],
        ttl=300,
    )
    ok, reason = _disposable_write_gate(
        ledger,
        token=good_tok,
        required_verb="arif_seal",
        payload={"id": "good-1", "note": "AUDIT-DUMMY"},
    )
    assert ok is True and reason == "WRITTEN"
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["id"] == "good-1"
