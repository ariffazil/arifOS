"""
WAJIB-4 delegation attenuation - executable regression (2026-12-22).

Closes the evidence gap documented in conformance/T3_WAJIB_XFAIL.py:
child_authority <= parent_authority, enforced at the ONLY sanctioned child
mint path (act_token.mint_child_act).

Judge: this file. Pass = every row of the acceptance matrix behaves as
stated. Fail = the kernel can still mint a child wider than its parent.

Synthetic identities only. No production credentials, no network.
"""

from __future__ import annotations

import time

import pytest

from arifosmcp.runtime.act_token import (
    MAX_DELEGATION_DEPTH,
    DelegationDenied,
    mint_act,
    mint_child_act,
    verify_act,
)


def _parent(auth: str = "LIMITED_MUTATE", ttl: int = 3600, **kw):
    token, claims = mint_act(sid="S-parent", actor="333-agi", auth=auth, av=True, ttl=ttl, **kw)
    return token, claims


def test_observe_parent_observe_child_allowed():
    ptok, _ = _parent("OBSERVE_ONLY")
    ctok, cclaims = mint_child_act(
        parent_token=ptok, child_sid="S-child", child_actor="child-a", requested_auth="OBSERVE_ONLY"
    )
    assert verify_act(ctok) is not None
    assert cclaims["auth"] == "OBSERVE_ONLY"
    assert cclaims["parent_sid"] == "S-parent"
    assert cclaims["delegation_depth"] == 1


def test_observe_parent_cannot_spawn_mutate_child():
    ptok, _ = _parent("OBSERVE_ONLY")
    with pytest.raises(DelegationDenied) as e:
        mint_child_act(
            parent_token=ptok,
            child_sid="S-child",
            child_actor="child-a",
            requested_auth="LIMITED_MUTATE",
        )
    assert "exceeds parent" in str(e.value)


def test_child_cannot_exceed_parent_band():
    ptok, _ = _parent("LIMITED_MUTATE")
    for higher in ("FULL", "SOVEREIGN"):
        with pytest.raises(DelegationDenied):
            mint_child_act(
                parent_token=ptok,
                child_sid="S-child",
                child_actor="child-a",
                requested_auth=higher,
            )


def test_reduced_scope_child_allowed_and_narrowed():
    ptok, pclaims = _parent("LIMITED_MUTATE")
    ctok, cclaims = mint_child_act(
        parent_token=ptok, child_sid="S-child", child_actor="child-a", requested_auth="OBSERVE_ONLY"
    )
    assert cclaims["auth"] == "OBSERVE_ONLY"
    assert set(cclaims["allowed"]) <= set(pclaims["allowed"])
    assert "arif_forge" not in cclaims["allowed"]


def test_expired_parent_denied():
    ptok, _ = _parent("LIMITED_MUTATE", ttl=1)
    time.sleep(1.2)
    with pytest.raises(DelegationDenied) as e:
        mint_child_act(
            parent_token=ptok,
            child_sid="S-child",
            child_actor="child-a",
            requested_auth="OBSERVE_ONLY",
        )
    assert "expired" in str(e.value).lower()


def test_child_expiry_never_exceeds_parent():
    ptok, pclaims = _parent("LIMITED_MUTATE", ttl=60)
    _, cclaims = mint_child_act(
        parent_token=ptok,
        child_sid="S-child",
        child_actor="child-a",
        requested_auth="OBSERVE_ONLY",
        ttl=86400,
    )
    assert cclaims["exp"] <= pclaims["exp"]


def test_unknown_parent_denied():
    with pytest.raises(DelegationDenied):
        mint_child_act(
            parent_token="act_v1.bogus.bogus",
            child_sid="S-child",
            child_actor="child-a",
            requested_auth="OBSERVE_ONLY",
        )


def test_unverified_actor_parent_denied():
    ptok, _ = mint_act(sid="S-parent", actor="anon", auth="LIMITED_MUTATE", av=False)
    with pytest.raises(DelegationDenied) as e:
        mint_child_act(
            parent_token=ptok, child_sid="S-child", child_actor="child-a", requested_auth="OBSERVE_ONLY"
        )
    assert "actor" in str(e.value).lower()


def test_operator_request_cannot_widen_child():
    ptok, _ = _parent("OBSERVE_ONLY")
    with pytest.raises(DelegationDenied):
        mint_child_act(
            parent_token=ptok,
            child_sid="S-child",
            child_actor="child-a",
            requested_auth="FULL",
            operator_requested=True,
        )


def test_depth_limit_enforced():
    tok, _ = _parent("LIMITED_MUTATE")
    for depth in range(1, MAX_DELEGATION_DEPTH + 1):
        tok, claims = mint_child_act(
            parent_token=tok,
            child_sid=f"S-child-{depth}",
            child_actor=f"child-{depth}",
            requested_auth="OBSERVE_ONLY",
            redelegation_allowed=True,
        )
        assert claims["delegation_depth"] == depth
    with pytest.raises(DelegationDenied) as e:
        mint_child_act(
            parent_token=tok,
            child_sid="S-too-deep",
            child_actor="child-deep",
            requested_auth="OBSERVE_ONLY",
            redelegation_allowed=True,
        )
    assert "depth" in str(e.value).lower()


def test_redelegation_requires_parent_permission():
    ptok, _ = _parent("LIMITED_MUTATE")
    ctok, _ = mint_child_act(
        parent_token=ptok,
        child_sid="S-child",
        child_actor="child-a",
        requested_auth="OBSERVE_ONLY",
        redelegation_allowed=False,
    )
    with pytest.raises(DelegationDenied) as e:
        mint_child_act(
            parent_token=ctok,
            child_sid="S-grandchild",
            child_actor="child-b",
            requested_auth="OBSERVE_ONLY",
        )
    assert "redelegat" in str(e.value).lower()


def test_lineage_cannot_be_injected_via_mint_act():
    with pytest.raises(Exception):
        mint_act(
            sid="S-forge",
            actor="child-a",
            auth="FULL",
            av=True,
            extra_claims={"parent_sid": "S-parent", "delegation_depth": 1},
        )


def test_child_verbs_subset_of_parent():
    ptok, pclaims = _parent("FULL")
    _, cclaims = mint_child_act(
        parent_token=ptok,
        child_sid="S-child",
        child_actor="child-a",
        requested_auth="LIMITED_MUTATE",
    )
    assert set(cclaims["allowed"]) <= set(pclaims["allowed"])


def test_extra_claims_cannot_inflate_stated_authority():
    """Regression (audit 2026-12-22, KVM8): extra_claims={"auth": "FULL"} used
    to rewrite a signed token's stated authority while `allowed` stayed narrow.
    mint_child_act() reads parent auth from claims["auth"], so a forged parent
    could then mint a FULL child."""
    with pytest.raises(ValueError):
        mint_act(
            sid="S-inflate",
            actor="arif",
            auth="OBSERVE_ONLY",
            av=True,
            extra_claims={"auth": "FULL"},
        )


def test_extra_claims_rejected_from_any_non_delegation_caller():
    """extra_claims is reserved for mint_child_act(); no other caller may set
    any claim on a minted token."""
    with pytest.raises(ValueError):
        mint_act(
            sid="S-inject",
            actor="arif",
            auth="OBSERVE_ONLY",
            av=True,
            extra_claims={"sid": "S-someone-else"},
        )

