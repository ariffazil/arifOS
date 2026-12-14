"""I3 — no predictable signing fallback (AUTH-ZEN-002 P0-A).

session.py used the literal b"fallback-ephemeral-secret" when ARIFOS_SESSION_SECRET was
absent, so any process without the env signed session tokens with a key anyone can read
in the source. Expected: same resolver as act_token — fail closed in strict/production,
process-local random otherwise. Synthetic environment only; no real key material.
"""
import importlib

import pytest

LITERAL = b"fallback-ephemeral-secret"  # pragma: allowlist secret


def _clean_env(monkeypatch, tmp_path):
    for k in ("ARIFOS_SESSION_SECRET", "ARIFOS_SESSION_SECRET_FILE", "ARIFOS_ENV", "ARIFOS_STRICT_MODE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    import arifosmcp.runtime.act_token as act_token

    # no key files on the synthetic host
    monkeypatch.setattr(act_token, "_PROD_SIGNING_KEY_PATHS", (str(tmp_path / "absent"),))
    monkeypatch.setattr(act_token.Path, "is_file", lambda self: False, raising=False)
    return act_token


def test_session_secret_is_not_the_published_literal(monkeypatch, tmp_path):
    _clean_env(monkeypatch, tmp_path)
    from arifosmcp.runtime import session

    assert session._get_signing_secret() != LITERAL


def test_session_secret_fails_closed_in_production(monkeypatch, tmp_path):
    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ARIFOS_ENV", "production")
    from arifosmcp.runtime import session

    with pytest.raises(RuntimeError):
        session._get_signing_secret()


def test_session_secret_uses_env_when_present(monkeypatch, tmp_path):
    _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", "synthetic-test-key")  # pragma: allowlist secret
    from arifosmcp.runtime import session

    assert session._get_signing_secret() == b"synthetic-test-key"


def test_session_and_act_share_one_resolver(monkeypatch, tmp_path):
    act_token = _clean_env(monkeypatch, tmp_path)
    from arifosmcp.runtime import session

    assert session._get_signing_secret() == act_token._get_signing_secret()


def test_no_literal_signing_fallback_left_in_package():
    """Every signing-secret resolver in the package must avoid the published literal."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "arifosmcp"
    offenders = [
        str(p.relative_to(root.parent))
        for p in root.rglob("*.py")
        if 'secret = "fallback-ephemeral-secret"' in p.read_text(errors="ignore")
    ]
    assert offenders == [], offenders
