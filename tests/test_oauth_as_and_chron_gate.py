"""Tests for arifOS OAuth 2.1 AS (DCR + CIMD + PKCE S256) and CHRON /gate/check."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from arifosmcp.runtime import oauth_as
from arifosmcp.runtime.oauth_as import (
    OAuthAS,
    OAuthError,
    compute_pkce_s256,
    issue_access_token,
    verify_access_token,
)
from arifosmcp.runtime.rest_routes.rest_routes import register_rest_routes

SIGNING_KEY = "test-signing-key-f13-sovereign-32bytes!!"


class _FakeMCP:
    def __init__(self) -> None:
        self.routes: list[Route] = []

    def custom_route(self, path: str, methods: list[str] | None = None):
        def decorator(fn):
            self.routes.append(Route(path, fn, methods=methods or ["GET"]))
            return fn

        return decorator

    def tool(self, *args, **kwargs):
        return lambda fn: fn


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ARIFOS_OAUTH_SIGNING_KEY", SIGNING_KEY)
    monkeypatch.delenv("ARIFOS_DECLARED_ORGANS_EXTRA", raising=False)
    monkeypatch.delenv("ARIFOS_OAUTH_INTROSPECT_SECRET", raising=False)
    fresh_as = OAuthAS()
    monkeypatch.setattr(oauth_as, "_DEFAULT_OAUTH_AS", fresh_as)
    fake = _FakeMCP()
    register_rest_routes(fake, {})
    app = Starlette(routes=fake.routes)
    return TestClient(app), fresh_as


def _pkce_pair() -> tuple[str, str]:
    verifier = "v" * 48
    return verifier, compute_pkce_s256(verifier)


# 1. P0: Granite DECLARED_ORGANS allows chron+wellness+well, blocks fed+phantom
def test_gate_check_allows_chron_wellness_and_blocks_fed_phantom(client):
    tc, _ = client
    for allowed in (
        "chron.arif-fazil.com",
        "wellness.arif-fazil.com",
        "well.arif-fazil.com",
        "geox.arif-fazil.com",
    ):
        r = tc.get("/gate/check", headers={"X-Forwarded-Host": allowed})
        assert r.status_code == 200, f"expected 200 for {allowed}, got {r.status_code}"
        assert r.headers.get("X-Gate-Verdict") == "PASS"

    for denied in ("fed.arif-fazil.com", "phantom.arif-fazil.com", "evil.arif-fazil.com"):
        r = tc.get("/gate/check", headers={"X-Forwarded-Host": denied})
        assert r.status_code == 403, f"expected 403 for {denied}, got {r.status_code}"


def test_gate_check_ignores_env_extra_organs(monkeypatch):
    monkeypatch.setenv("ARIFOS_DECLARED_ORGANS_EXTRA", "fed.arif-fazil.com,custom-organ.arif-fazil.com")
    fake = _FakeMCP()
    register_rest_routes(fake, {})
    tc = TestClient(Starlette(routes=fake.routes))
    assert tc.get("/gate/check", headers={"X-Forwarded-Host": "custom-organ.arif-fazil.com"}).status_code == 403
    assert tc.get("/gate/check", headers={"X-Forwarded-Host": "fed.arif-fazil.com"}).status_code == 403
    assert tc.get("/gate/check", headers={"X-Forwarded-Host": "unknown.example.com"}).status_code == 403


# 2. P1: OAuth AS metadata advertises CIMD, DCR, auth methods
def test_oauth_discovery_metadata(client):
    tc, _ = client
    r = tc.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    data = r.json()
    assert data["registration_endpoint"].endswith("/api/auth/register")
    assert data["client_id_metadata_document_supported"] is True
    assert set(data["token_endpoint_auth_methods_supported"]) == {"none", "client_secret_post"}
    assert "S256" in data["code_challenge_methods_supported"]
    assert data["introspection_endpoint"].endswith("/api/auth/introspect")


# 3. DCR registers valid client and rejects non-HTTPS redirect_uri
def test_dcr_register_and_reject_invalid_redirect(client):
    tc, _ = client
    ok = tc.post(
        "/api/auth/register",
        json={
            "client_name": "Claude Test",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert ok.status_code == 201
    body = ok.json()
    assert body["client_id"].startswith("arif_cli_")
    assert body["redirect_uris"] == ["https://claude.ai/api/mcp/auth_callback"]

    bad_http = tc.post(
        "/api/auth/register",
        json={"redirect_uris": ["http://evil.example.com/callback"]},
    )
    assert bad_http.status_code == 400
    assert bad_http.json()["error"] == "invalid_redirect_uri"

    bad_frag = tc.post(
        "/api/auth/register",
        json={"redirect_uris": ["https://claude.ai/cb#frag"]},
    )
    assert bad_frag.status_code == 400


# 4. CIMD discovery + SSRF protection
def test_cimd_discovery_and_ssrf_guard():
    cimd_url = "https://client.example.org/oauth-client.json"
    fetcher = MagicMock(
        return_value={
            "client_id": cimd_url,
            "client_name": "Example CIMD Client",
            "redirect_uris": ["https://client.example.org/callback"],
            "token_endpoint_auth_method": "none",
        }
    )
    public_dns = lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))]
    oas = OAuthAS(cimd_fetcher=fetcher, dns_resolver=public_dns)
    rec = oas.resolve_client(cimd_url)
    assert rec.source == "cimd"
    assert rec.client_id == cimd_url
    assert fetcher.call_count == 1

    # SSRF literals MUST fail before fetcher is ever called.
    for evil in (
        "https://127.0.0.1/meta.json",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal.json",
        "http://client.example.org/insecure.json",
    ):
        with pytest.raises(OAuthError) as exc_info:
            oas.resolve_client(evil)
        assert exc_info.value.error == "invalid_client"

    # DNS resolving to private IP MUST also be blocked.
    priv_dns = lambda host, port, type=0: [(2, 1, 6, "", ("192.168.1.5", port))]
    oas_priv = OAuthAS(cimd_fetcher=fetcher, dns_resolver=priv_dns)
    with pytest.raises(OAuthError):
        oas_priv.resolve_client("https://rebind.example.org/meta.json")
    assert fetcher.call_count == 1  # never called for SSRF targets


# 5. Full PKCE S256 flow succeeds; wrong verifier rejected
def test_pkce_s256_full_flow_and_wrong_verifier_rejected(client):
    tc, _ = client
    reg = tc.post(
        "/api/auth/register",
        json={
            "client_name": "PKCE Client",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    ).json()
    cid = reg["client_id"]
    ru = "https://claude.ai/api/mcp/auth_callback"
    verifier, challenge = _pkce_pair()

    # Step 1: GET /api/auth/authorize renders ticket form
    auth_page = tc.get(
        "/api/auth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": ru,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read_only",
            "state": "xyz123",
            "resource": "https://chron.arif-fazil.com/mcp",
        },
    )
    assert auth_page.status_code == 200
    assert 'name="ticket" value="' in auth_page.text
    ticket = auth_page.text.split('name="ticket" value="')[1].split('"')[0]

    # Step 2: Approve -> 302 with single-use code
    approve = tc.post(
        "/api/auth/authorize/approve",
        data={"ticket": ticket},
        follow_redirects=False,
    )
    assert approve.status_code == 302
    loc = approve.headers["location"]
    assert loc.startswith(ru + "?")
    from urllib.parse import parse_qs, urlsplit

    qs = parse_qs(urlsplit(loc).query)
    code = qs["code"][0]
    assert qs["state"][0] == "xyz123"

    # Step 3: Wrong verifier -> 400 (and consumes code!)
    bad = tc.post(
        "/api/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "redirect_uri": ru,
            "code_verifier": "wrong" * 10,
        },
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_grant"

    # Step 4: Fresh code with matching verifier -> 200 + verifiable JWT
    auth_page2 = tc.get(
        "/api/auth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": ru,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read_only",
            "resource": "https://chron.arif-fazil.com/mcp",
        },
    )
    ticket2 = auth_page2.text.split('name="ticket" value="')[1].split('"')[0]
    code2 = parse_qs(
        urlsplit(
            tc.post("/api/auth/authorize/approve", data={"ticket": ticket2}, follow_redirects=False).headers["location"]
        ).query
    )["code"][0]

    tok = tc.post(
        "/api/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": cid,
            "redirect_uri": ru,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    tj = tok.json()
    assert tj["token_type"] == "Bearer"
    assert tj["scope"] == "mcp:read_only"

    claims = verify_access_token(
        tj["access_token"],
        signing_key=SIGNING_KEY,
        expected_aud="https://chron.arif-fazil.com/mcp",
    )
    assert claims["client_id"] == cid

    # Replay of code2 MUST fail
    replay = tc.post(
        "/api/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": cid,
            "redirect_uri": ru,
            "code_verifier": verifier,
        },
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


# 6. Redirect-URI mismatch & XSS escaping
def test_redirect_uri_mismatch_and_xss_escaped(client):
    tc, _ = client
    reg = tc.post(
        "/api/auth/register",
        json={
            "client_name": '<script>alert("xss")</script>',
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    ).json()
    cid = reg["client_id"]
    _, challenge = _pkce_pair()

    # Mismatched redirect URI rejected at authorize
    mismatch = tc.get(
        "/api/auth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://evil.example.com/steal",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error"] == "invalid_redirect_uri"

    # XSS in client_name is escaped in consent page
    ok_page = tc.get(
        "/api/auth/authorize",
        params={
            "client_id": cid,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert ok_page.status_code == 200
    assert "<script>" not in ok_page.text
    assert "&lt;script&gt;" in ok_page.text


# 7. Empty body, garbage code, unknown client all rejected (no mock token leak)
def test_token_endpoint_rejects_empty_and_garbage(client):
    tc, _ = client
    assert tc.post("/api/auth/token", data={}).status_code == 400
    assert (
        tc.post(
            "/api/auth/token",
            data={
                "grant_type": "authorization_code",
                "code": "garbage",
                "client_id": "nobody",
                "redirect_uri": "https://evil.example.com/cb",
                "code_verifier": "x" * 48,
            },
        ).status_code
        == 400
    )


# 8. Introspect + tampered/expired token rejection
def test_introspect_and_tampered_or_expired_token(client):
    tc, _ = client
    good = issue_access_token(
        issuer="https://mcp.arif-fazil.com",
        subject="f13-sovereign",
        audience="https://chron.arif-fazil.com/mcp",
        client_id="cli-1",
        scope="mcp:read_only",
        signing_key=SIGNING_KEY,
        ttl_s=300,
    )
    r_ok = tc.post("/api/auth/introspect", data={"token": good})
    assert r_ok.status_code == 200
    assert r_ok.json()["active"] is True
    assert r_ok.json()["client_id"] == "cli-1"

    tampered = good[:-2] + ("AA" if not good.endswith("AA") else "BB")
    r_bad = tc.post("/api/auth/introspect", data={"token": tampered})
    assert r_bad.status_code == 200
    assert r_bad.json()["active"] is False

    expired = issue_access_token(
        issuer="https://mcp.arif-fazil.com",
        subject="f13-sovereign",
        audience="https://chron.arif-fazil.com/mcp",
        client_id="cli-1",
        scope="mcp:read_only",
        signing_key=SIGNING_KEY,
        ttl_s=10,
        now=1000,
    )
    r_exp = tc.post("/api/auth/introspect", data={"token": expired})
    assert r_exp.status_code == 200
    assert r_exp.json()["active"] is False
