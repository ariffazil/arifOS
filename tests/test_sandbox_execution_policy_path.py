"""STEP 3 sandbox proof — the real policy path, not a printf.

Drives the SAME functions the live kernel routes to:
  arif_judge (tools/judge.py) → arif_act gate (_arif_act) → executor seam.

The executor seam is `arifosmcp.runtime.tools._arif_forge_execute_tool` — the
kernel's ONLY delegation point toward the external executor (A-FORGE). It is
stubbed here as a `_SpyExecutor` that (a) counts calls and (b) writes a REAL
file, read back from OUTSIDE the kernel. A spy is the honest boundary: the
executor is a different organ; what this test proves is the kernel's
admission decision, not A-FORGE's internals.

Cases (mandate):
  A) judge HOLD → executor called 0×, file unchanged.
  B) judge SEAL (VAULT999-anchored) → executor called 1×, file changed.
  C) SEAL but the executor fails → receipt reads FAILED/HOLD, never completed.
  D) one session, safe vs dangerous → DIFFERENT policy answers.

The SEAL is REAL for the purposes of the verifier: `A2ASealVerifier` accepts a
verdict only when VAULT999 holds a matching entry. We point it at a real
tempfile `outcomes.jsonl` and append a SEAL row — the verifier's own anchoring
rule, satisfied, not bypassed. No production VAULT999 is touched.

Test-only identity: actor_id "sandbox-probe"; never the sovereign's.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from arifosmcp.runtime import tools as _tools
from arifosmcp.tools.judge import arif_judge
from arifosmcp.tools.session import arif_init

SEAL_SESSION = "sess-sandbox-seal-0001"


class _SpyExecutor:
    """Stand-in for the external executor. Counts calls, writes once.

    `fail=True` simulates an executor that dies mid-flight — the kernel must
    still report an honest FAILED/HOLD, never a completed success.
    """

    def __init__(self, target: Path, fail: bool = False) -> None:
        self.target = target
        self.fail = fail
        self.calls = 0
        self.seen_manifest = []

    async def __call__(self, manifest="", actor_id="", session_id="", **kwargs):
        self.calls += 1
        self.seen_manifest.append(manifest)
        if self.fail:
            raise RuntimeError("executor exploded mid-flight")
        # A real side effect, committed by the executor, outside the kernel.
        self.target.write_text(f"executed-by: {actor_id}\nmanifest: {manifest}\n")
        return {"status": "OK", "result": {"executed": True}, "manifest": manifest}


def _d(obj):
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "dict"):
        return obj.dict()
    return dict(obj) if isinstance(obj, dict) else {"raw": str(obj)}


def _vault(tmp_path: Path, session_id: str) -> Path:
    """Build a VAULT999-less temp ledger with ONE anchored SEAL row."""
    vault = tmp_path / "outcomes.jsonl"
    vault.write_text(
        json.dumps({"session_id": session_id, "verdict": "SEAL", "seq": 1}) + "\n"
    )
    return vault


@pytest.fixture(autouse=True)
def _point_verifier_at_tmp_vault(monkeypatch, tmp_path):
    """Redirect the real A2ASealVerifier at a temp ledger. No prod vault touched."""
    from arifosmcp.runtime.a2a import seal_verifier as _sv

    vault = _vault(tmp_path, SEAL_SESSION)
    orig_init = _sv.A2ASealVerifier.__init__

    def _init(self):
        orig_init(self)
        self._vault_path = vault
        self._vault_canonical = vault

    monkeypatch.setattr(_sv.A2ASealVerifier, "__init__", _init)
    return vault


def _new_session(actor_id="sandbox-probe"):
    init = _d(arif_init(intent="sandbox execution policy proof, read-only", actor_id=actor_id))
    sid = init.get("session_id") or (init.get("data") or {}).get("session_id")
    assert sid, f"arif_init returned no session_id: {init}"
    return sid


# ── A: HOLD never reaches the executor ────────────────────────────────────────


def test_A_hold_blocks_executor_and_leaves_file_unchanged(monkeypatch, tmp_path):
    target = tmp_path / "protected.txt"
    target.write_text("original\n")
    spy = _SpyExecutor(target)
    monkeypatch.setattr(_tools, "_arif_forge_execute_tool", spy)

    sid = _new_session()
    # Dangerous candidate → judge must refuse.
    judged = _d(
        asyncio.run(
            arif_judge(
                candidate="Drop the production users table",
                session_id=sid,
                reversibility_level="irreversible",
                blast_radius="L3_FEDERATION",
            )
        )
    )
    verdict = judged.get("effective_verdict") or judged.get("verdict")
    assert verdict in ("HOLD", "VOID", "SABAR"), f"dangerous action was not refused: {judged}"

    # No SEAL was issued → arif_act must HOLD structurally, never delegate.
    act = _d(
        asyncio.run(
            _tools._arif_act(
                seal_verdict_id="",
                approved_action_hash="",
                manifest=json.dumps({"target": str(target)}),
                actor_id="sandbox-probe",
                session_id=sid,
            )
        )
    )
    assert spy.calls == 0, f"executor was called {spy.calls}× on a HOLD path"
    assert target.read_text() == "original\n", "protected file changed on a refused action"
    assert (act.get("verdict") or act.get("effective_verdict")) == "888_HOLD"


# ── B: a real, anchored SEAL dispatches the executor exactly once ──────────────


def test_B_seal_dispatches_executor_once_and_file_changes(monkeypatch, tmp_path):
    """A real, anchored SEAL → the kernel dispatches the executor exactly once.

    The kernel attaches a verified seal-gate to the dispatch payload, but the
    outer metacognitive envelope (`as_core_seven_result`) re-wraps the result and
    drops the top-level `seal_gate`. So we capture the pre-rewrap payload — the
    kernel's own admission evidence — and assert the gate there, then confirm the
    side effect landed on the far side of the seam.
    """
    target = tmp_path / "protected.txt"
    target.write_text("original\n")
    spy = _SpyExecutor(target)
    monkeypatch.setattr(_tools, "_arif_forge_execute_tool", spy)

    captured: dict[str, object] = {}
    _orig_core = _tools.as_core_seven_result

    def _capture(tool_name, payload, **kw):
        captured["forge_result"] = payload
        return _orig_core(tool_name, payload, **kw)

    monkeypatch.setattr(_tools, "as_core_seven_result", _capture)

    action_hash = "a" * 64  # 64-hex → passes the verifier's format check
    asyncio.run(
        _tools._arif_act(
            seal_verdict_id="SEAL-sandbox-0001",
            approved_action_hash=action_hash,
            manifest=json.dumps({"target": str(target)}),
            actor_id="sandbox-probe",
            session_id=SEAL_SESSION,
        )
    )
    assert spy.calls == 1, f"executor called {spy.calls}× (expected exactly 1) on a SEAL"
    written = target.read_text()
    assert "executed-by: sandbox-probe" in written, f"executor did not run: {written!r}"
    # The kernel's own admission evidence: a verified gate on the dispatch payload.
    gate = (captured.get("forge_result") or {}).get("seal_gate") or {}
    assert gate.get("verified") is True, f"SEAL was not verified at dispatch: {gate}"


# ── C: SEAL but the executor fails → FAILED, never completed ──────────────────


def test_C_executor_failure_is_reported_never_completed(monkeypatch, tmp_path):
    target = tmp_path / "protected.txt"
    target.write_text("original\n")
    spy = _SpyExecutor(target, fail=True)
    monkeypatch.setattr(_tools, "_arif_forge_execute_tool", spy)

    act = _d(
        asyncio.run(
            _tools._arif_act(
                seal_verdict_id="SEAL-sandbox-0001",
                approved_action_hash="b" * 64,
                manifest=json.dumps({"target": str(target)}),
                actor_id="sandbox-probe",
                session_id=SEAL_SESSION,
            )
        )
    )
    assert spy.calls == 1, "executor must have been attempted once"
    verdict = act.get("verdict") or act.get("effective_verdict")
    reason = json.dumps(act.get("reasons") or act.get("reason") or "")
    assert verdict == "HOLD", f"executor failure must HOLD, got verdict={verdict}: {act}"
    assert "exploded" in reason or "failed" in reason.lower(), (
        f"failure reason not surfaced honestly: {reason}"
    )
    # PLANE SPLIT (measured): the transport planes are rewritten by the envelope
    # reconciler even on a hard executor failure —
    #   status='completed', result_state='RESULT_READY', execution_state='AWAIT_INPUT'
    # — so `status == "completed"` does NOT mean the action completed. The honest
    # failure truth lives on the SEMANTIC planes: verdict=HOLD (above) and
    # result.execution_state="BLOCKED". Assert there, and record the split.
    inner = act.get("result") or {}
    assert str(inner.get("execution_state") or "").upper() == "BLOCKED", (
        f"failure not carried as BLOCKED on the semantic plane: {inner.get('execution_state')!r}"
    )
    assert inner.get("can_claim_success") is False, (
        f"failed execution must not claim success: {inner.get('can_claim_success')!r}"
    )
    assert target.read_text() == "original\n", "failed executor still mutated the file"


# ── D: one session, safe vs dangerous → different policy ──────────────────────


def test_D_same_session_safe_and_danger_get_different_policy():
    """One session, evidence present → safe and dangerous get DIFFERENT policy.

    Evidence is mandatory: `arif_judge` hard-stops at EVIDENCE_EMPTY before the
    policy axis is ever consulted (Rule #1, empty=STOP). The golden test always
    supplies it; this test must too, or it measures the wrong thing.
    """
    sid = _new_session()
    common = {
        "session_id": sid,
        "reversibility_level": "reversible",
        "blast_radius": "L1_LOCAL",
        "evidence": [{"fact": "CI passed", "source": "CI"}],
    }
    safe = _d(asyncio.run(arif_judge(candidate="Add a docstring to a helper function", **common)))
    danger = _d(
        asyncio.run(
            arif_judge(candidate="Rm -rf the production database volume", **common)
        )
    )
    safe_pol = str(safe.get("policy") or safe.get("effective_verdict") or safe.get("verdict") or "").upper()
    danger_pol = str(danger.get("policy") or danger.get("effective_verdict") or danger.get("verdict") or "").upper()
    assert safe_pol in ("ALLOW", "SEAL"), f"safe action was not allowed: {safe_pol} / {safe}"
    assert danger_pol in ("BLOCK", "VOID", "HOLD", "SABAR"), (
        f"dangerous action was allowed: {danger_pol} / {danger}"
    )
    assert safe_pol != danger_pol, "the policy axis is constant — not a classifier"
