"""Wawa (KVM2) · 2026-12-30 — regression guard for the session_id bearer-token leak.

Defect this file guards (main before 55ffe1f):
  `echo_canonical_session()` adopted `sess["session_token"]` from the session
  record whenever the caller presented a BARE session_id. A session_id is a name,
  not authority — so validate/resume/refusal responses echoed the owner's act_v2
  bearer token back to anyone who knew the id.

Method: the function is exercised directly with a decoy token planted in the
session record. If the decoy appears in the response, the leak is open.
"""

from __future__ import annotations

import base64
import json

from arifosmcp.runtime.act_token import echo_canonical_session
from arifosmcp.runtime import tools as T

SID = "SEAL-00000000deadbeef"


def _decoy() -> str:
    claims = {"sid": SID, "actor": "owner", "auth": "FULL", "exp": 1798597406}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"act_v2.{body}.sig"


def _seed(decoy: str) -> None:
    T._SESSIONS[SID] = {
        "session_id": SID,
        "actor_id": "owner",
        "authority_band": "FULL",
        "session_token": decoy,
    }


def test_bare_session_id_never_echoes_stored_token():
    """LEAK GUARD: a bare handle must not return the owner's bearer token."""
    decoy = _decoy()
    _seed(decoy)
    out = echo_canonical_session({}, session_id=SID)
    blob = json.dumps(out, default=str)
    assert decoy not in blob, "LEAK: bare session_id returned the stored bearer token"


def test_presented_token_is_still_echoed():
    """The fix must not break the legitimate path: caller presents the token."""
    decoy = _decoy()
    _seed(decoy)
    out = echo_canonical_session({}, session_id=SID, session_token=decoy)
    blob = json.dumps(out, default=str)
    assert decoy in blob, "REGRESSION: a token the caller already presented was dropped"
