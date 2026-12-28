"""OAuth 2.1 Authorization Server core for arifOS MCP Federation.

Implements:
- RFC 7591 Dynamic Client Registration (DCR)
- Client ID Metadata Documents (CIMD) with strict SSRF guard
- Authorization Code flow with mandatory PKCE S256
- Atomic single-use authorization codes (replay-proof)
- HS256 compact JWT access tokens signed with ARIFOS_OAUTH_SIGNING_KEY
  (fail-closed when signing key is absent; zero hardcoded secret fallback)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

SUPPORTED_AUTH_METHODS = frozenset({"none", "client_secret_post"})
SUPPORTED_CODE_CHALLENGE_METHODS = frozenset({"S256"})
SUPPORTED_SCOPES = frozenset({"openid", "profile", "mcp:full", "mcp:read_only"})
DEFAULT_AUTH_CODE_TTL_S = 120
DEFAULT_CONSENT_TICKET_TTL_S = 300
DEFAULT_ACCESS_TOKEN_TTL_S = 3600
DEFAULT_CIMD_TTL_S = 300
MAX_CIMD_BYTES = 65536
CIMD_TIMEOUT_S = 5.0


class OAuthError(Exception):
    """Structured OAuth 2.1 error suitable for JSON responses."""

    def __init__(self, error: str, description: str, status_code: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code

    def to_dict(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def compute_pkce_s256(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return _b64url_encode(digest)


def validate_redirect_uri(uri: str) -> str:
    """Allow HTTPS redirect URIs, or loopback HTTP URIs without fragments."""
    if not isinstance(uri, str) or not uri.strip():
        raise OAuthError("invalid_redirect_uri", "redirect_uri must be a non-empty string")
    raw = uri.strip()
    parsed = urllib.parse.urlsplit(raw)
    if parsed.fragment:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must not contain a fragment")
    if parsed.scheme == "https" and parsed.netloc:
        return raw
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return raw
    raise OAuthError(
        "invalid_redirect_uri",
        "redirect_uri must use https:// or loopback http:// (127.0.0.1/localhost)",
    )


def _check_public_host(url: str, resolver: Callable[..., list[Any]] | None = None) -> None:
    """Block SSRF targets: HTTPS only, disallow private/loopback/link-local/reserved IPs."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise OAuthError("invalid_client", "CIMD client_id must be an https:// URL")
    host = parsed.hostname.strip().lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost"):
        raise OAuthError("invalid_client", "CIMD host rejected (loopback)")
    # If hostname is a literal IP, check it directly before DNS lookup.
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if not ip_literal.is_global:
            raise OAuthError("invalid_client", f"CIMD IP rejected (non-global: {ip_literal})")
        return

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OAuthError("invalid_client", f"CIMD host resolution failed: {exc}") from exc
    if not infos:
        raise OAuthError("invalid_client", "CIMD host resolved to no addresses")
    for info in infos:
        addr_str = info[4][0]
        try:
            ip = ipaddress.ip_address(addr_str)
        except ValueError as exc:
            raise OAuthError("invalid_client", f"Invalid resolved IP: {addr_str}") from exc
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise OAuthError("invalid_client", f"CIMD target IP blocked (SSRF guard: {ip})")


def _default_cimd_fetcher(url: str) -> dict[str, Any]:
    _check_public_host(url)
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "arifOS-OAuthAS/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=CIMD_TIMEOUT_S) as resp:  # nosec B310
            if getattr(resp, "status", 200) != 200:
                raise OAuthError("invalid_client", f"CIMD HTTP {resp.status}")
            raw = resp.read(MAX_CIMD_BYTES + 1)
    except OAuthError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OAuthError("invalid_client", f"CIMD fetch failed: {exc}") from exc
    if len(raw) > MAX_CIMD_BYTES:
        raise OAuthError("invalid_client", "CIMD document exceeds 64KB limit")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise OAuthError("invalid_client", f"CIMD invalid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise OAuthError("invalid_client", "CIMD document must be a JSON object")
    return doc


def get_signing_key(explicit_key: str | None = None) -> str:
    """Resolve OAuth signing key; fail closed if absent or empty."""
    key = explicit_key if explicit_key is not None else os.environ.get("ARIFOS_OAUTH_SIGNING_KEY", "")
    key = (key or "").strip()
    if not key:
        raise RuntimeError("ARIFOS_OAUTH_SIGNING_KEY is not configured (fail-closed)")
    return key


def issue_access_token(
    *,
    issuer: str,
    subject: str,
    audience: str,
    client_id: str,
    scope: str,
    signing_key: str | None = None,
    ttl_s: int = DEFAULT_ACCESS_TOKEN_TTL_S,
    now: int | None = None,
) -> str:
    """Issue a compact HS256 JWT access token."""
    key = get_signing_key(signing_key)
    iat = int(time.time()) if now is None else int(now)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "iss": issuer,
        "sub": subject,
        "aud": audience,
        "client_id": client_id,
        "scope": scope,
        "iat": iat,
        "exp": iat + int(ttl_s),
        "jti": secrets.token_hex(16),
    }
    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':'), sort_keys=True).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8'))}"
    )
    sig = hmac.new(key.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(sig)}"


def verify_access_token(
    token: str,
    *,
    signing_key: str | None = None,
    expected_aud: str | None = None,
    required_scope: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify a compact HS256 JWT access token. Raises OAuthError on any failure."""
    key = get_signing_key(signing_key)
    if not isinstance(token, str) or token.count(".") != 2:
        raise OAuthError("invalid_token", "Malformed bearer token", status_code=401)
    h_b64, p_b64, s_b64 = token.split(".")
    signing_input = f"{h_b64}.{p_b64}"
    expected_sig = _b64url_encode(
        hmac.new(key.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(s_b64, expected_sig):
        raise OAuthError("invalid_token", "Invalid token signature", status_code=401)
    try:
        header = json.loads(_b64url_decode(h_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
    except Exception as exc:
        raise OAuthError("invalid_token", f"Invalid token encoding: {exc}", status_code=401) from exc
    if header.get("alg") != "HS256":
        raise OAuthError("invalid_token", "Unsupported token algorithm", status_code=401)
    ts = int(time.time()) if now is None else int(now)
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or ts >= exp:
        raise OAuthError("invalid_token", "Token expired", status_code=401)
    if expected_aud is not None:
        aud = payload.get("aud")
        if isinstance(aud, list):
            aud_ok = expected_aud in aud
        else:
            aud_ok = aud == expected_aud
        if not aud_ok:
            raise OAuthError("invalid_token", "Token audience mismatch", status_code=401)
    if required_scope is not None:
        scopes = set(str(payload.get("scope", "")).split())
        if required_scope not in scopes:
            raise OAuthError("insufficient_scope", f"Missing scope: {required_scope}", status_code=403)
    return payload


@dataclass
class ClientRecord:
    client_id: str
    redirect_uris: list[str]
    token_endpoint_auth_method: str = "none"
    client_secret_hash: str | None = None
    client_name: str = ""
    source: str = "dcr"
    fetched_at: float = field(default_factory=time.time)


@dataclass
class ConsentTicket:
    ticket_id: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    scope: str
    state: str
    resource: str
    expires_at: float


@dataclass
class AuthCodeRecord:
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str
    resource: str
    subject: str
    expires_at: float


class OAuthAS:
    """Thread-safe OAuth 2.1 Authorization Server (DCR + CIMD + PKCE S256)."""

    def __init__(
        self,
        *,
        cimd_fetcher: Callable[[str], dict[str, Any]] | None = None,
        dns_resolver: Callable[..., list[Any]] | None = None,
        cimd_ttl_s: int = DEFAULT_CIMD_TTL_S,
        code_ttl_s: int = DEFAULT_AUTH_CODE_TTL_S,
        consent_ttl_s: int = DEFAULT_CONSENT_TICKET_TTL_S,
        token_ttl_s: int = DEFAULT_ACCESS_TOKEN_TTL_S,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, ClientRecord] = {}
        self._cimd_cache: dict[str, ClientRecord] = {}
        self._consent_tickets: dict[str, ConsentTicket] = {}
        self._auth_codes: dict[str, AuthCodeRecord] = {}
        self._cimd_fetcher = cimd_fetcher
        self._dns_resolver = dns_resolver
        self._cimd_ttl_s = cimd_ttl_s
        self._code_ttl_s = code_ttl_s
        self._consent_ttl_s = consent_ttl_s
        self._token_ttl_s = token_ttl_s
        self._time = time_fn or time.time

    def register_client(self, metadata: dict[str, Any]) -> dict[str, Any]:
        """RFC 7591 Dynamic Client Registration."""
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata", "Registration body must be a JSON object")
        raw_uris = metadata.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris:
            raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty list")
        redirect_uris = [validate_redirect_uri(u) for u in raw_uris]

        auth_method = str(metadata.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in SUPPORTED_AUTH_METHODS:
            raise OAuthError(
                "invalid_client_metadata",
                f"Unsupported token_endpoint_auth_method: {auth_method}",
            )
        client_name = str(metadata.get("client_name") or "").strip()[:128]
        client_id = f"arif_cli_{secrets.token_urlsafe(18)}"
        client_secret: str | None = None
        secret_hash: str | None = None
        if auth_method == "client_secret_post":
            client_secret = secrets.token_urlsafe(32)
            secret_hash = hashlib.sha256(client_secret.encode("utf-8")).hexdigest()

        now = self._time()
        record = ClientRecord(
            client_id=client_id,
            redirect_uris=redirect_uris,
            token_endpoint_auth_method=auth_method,
            client_secret_hash=secret_hash,
            client_name=client_name,
            source="dcr",
            fetched_at=now,
        )
        with self._lock:
            self._clients[client_id] = record

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(now),
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        }
        if client_name:
            resp["client_name"] = client_name
        if client_secret is not None:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return resp

    def resolve_client(self, client_id: str) -> ClientRecord:
        """Resolve a client from DCR store or HTTPS CIMD metadata URL."""
        cid = (client_id or "").strip()
        if not cid:
            raise OAuthError("invalid_client", "client_id is required")
        with self._lock:
            rec = self._clients.get(cid)
            if rec is not None:
                return rec
            cached = self._cimd_cache.get(cid)
            if cached is not None and (self._time() - cached.fetched_at) < self._cimd_ttl_s:
                return cached

        if cid.startswith("https://") or cid.startswith("http://"):
            # SSRF check always runs before any CIMD fetch (even with injected test fetcher)
            _check_public_host(cid, resolver=self._dns_resolver)
            fetcher = self._cimd_fetcher or _default_cimd_fetcher
            doc = fetcher(cid)
            if not isinstance(doc, dict) or doc.get("client_id") != cid:
                raise OAuthError("invalid_client", "CIMD metadata client_id mismatch")
            raw_uris = doc.get("redirect_uris")
            if not isinstance(raw_uris, list) or not raw_uris:
                raise OAuthError("invalid_client", "CIMD metadata missing redirect_uris")
            redirect_uris = [validate_redirect_uri(u) for u in raw_uris]
            auth_method = str(doc.get("token_endpoint_auth_method") or "none").strip()
            if auth_method not in SUPPORTED_AUTH_METHODS:
                raise OAuthError("invalid_client", f"CIMD unsupported auth method: {auth_method}")
            rec = ClientRecord(
                client_id=cid,
                redirect_uris=redirect_uris,
                token_endpoint_auth_method=auth_method,
                client_name=str(doc.get("client_name") or "").strip()[:128],
                source="cimd",
                fetched_at=self._time(),
            )
            with self._lock:
                self._cimd_cache[cid] = rec
            return rec

        raise OAuthError("invalid_client", "Unknown client_id")

    def normalize_scope(self, scope: str) -> str:
        requested = [s for s in (scope or "mcp:read_only").split() if s]
        if not requested:
            return "mcp:read_only"
        for s in requested:
            if s not in SUPPORTED_SCOPES:
                raise OAuthError("invalid_scope", f"Unsupported scope: {s}")
        return " ".join(dict.fromkeys(requested))

    def begin_authorization(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        response_type: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str = "mcp:read_only",
        state: str = "",
        resource: str = "",
    ) -> tuple[ClientRecord, ConsentTicket]:
        """Validate authorization request and issue a CSRF-bound consent ticket."""
        if response_type != "code":
            raise OAuthError("unsupported_response_type", "Only response_type=code is supported")
        if code_challenge_method not in SUPPORTED_CODE_CHALLENGE_METHODS:
            raise OAuthError("invalid_request", "PKCE code_challenge_method must be S256")
        if not code_challenge or len(code_challenge) < 43:
            raise OAuthError("invalid_request", "Valid PKCE code_challenge is required")
        client = self.resolve_client(client_id)
        ru = validate_redirect_uri(redirect_uri)
        if ru not in client.redirect_uris:
            raise OAuthError("invalid_redirect_uri", "redirect_uri does not match registered client", status_code=400)
        norm_scope = self.normalize_scope(scope)
        ticket = ConsentTicket(
            ticket_id=secrets.token_urlsafe(24),
            client_id=client.client_id,
            redirect_uri=ru,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=norm_scope,
            state=state,
            resource=resource,
            expires_at=self._time() + self._consent_ttl_s,
        )
        with self._lock:
            self._consent_tickets[ticket.ticket_id] = ticket
        return client, ticket

    def consume_consent_ticket(self, ticket_id: str) -> ConsentTicket:
        """Atomically consume a consent ticket (single-use)."""
        tid = (ticket_id or "").strip()
        if not tid:
            raise OAuthError("invalid_request", "Missing consent ticket")
        with self._lock:
            ticket = self._consent_tickets.pop(tid, None)
        if ticket is None or self._time() > ticket.expires_at:
            raise OAuthError("invalid_grant", "Consent ticket invalid or expired")
        return ticket

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        scope: str = "mcp:read_only",
        resource: str = "",
        subject: str = "f13-sovereign",
    ) -> str:
        """Create a single-use PKCE-bound authorization code."""
        code = f"ac_{secrets.token_urlsafe(24)}"
        rec = AuthCodeRecord(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            scope=scope,
            resource=resource,
            subject=subject,
            expires_at=self._time() + self._code_ttl_s,
        )
        with self._lock:
            self._auth_codes[code] = rec
        return code

    def exchange_code(
        self,
        *,
        grant_type: str,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        issuer: str,
        default_audience: str,
        client_secret: str | None = None,
        signing_key: str | None = None,
    ) -> dict[str, Any]:
        """Exchange an authorization code + PKCE verifier for a signed Bearer token."""
        if grant_type != "authorization_code":
            raise OAuthError("unsupported_grant_type", "Only authorization_code grant_type is supported")
        c = (code or "").strip()
        if not c or not (client_id or "").strip() or not (redirect_uri or "").strip() or not (code_verifier or "").strip():
            raise OAuthError("invalid_request", "grant_type, code, client_id, redirect_uri, and code_verifier are required")

        # Atomic pop guarantees single-use (replay impossible).
        with self._lock:
            rec = self._auth_codes.pop(c, None)
        if rec is None:
            raise OAuthError("invalid_grant", "Authorization code is invalid or already used")
        if self._time() > rec.expires_at:
            raise OAuthError("invalid_grant", "Authorization code expired")
        if not hmac.compare_digest(rec.client_id, client_id.strip()):
            raise OAuthError("invalid_grant", "client_id mismatch")
        if not hmac.compare_digest(rec.redirect_uri, redirect_uri.strip()):
            raise OAuthError("invalid_grant", "redirect_uri mismatch")

        client = self.resolve_client(rec.client_id)
        if client.token_endpoint_auth_method == "client_secret_post":
            if not client_secret:
                raise OAuthError("invalid_client", "client_secret is required", status_code=401)
            presented_hash = hashlib.sha256(client_secret.encode("utf-8")).hexdigest()
            if not client.client_secret_hash or not hmac.compare_digest(client.client_secret_hash, presented_hash):
                raise OAuthError("invalid_client", "Invalid client_secret", status_code=401)

        try:
            computed = compute_pkce_s256(code_verifier.strip())
        except UnicodeEncodeError as exc:
            raise OAuthError("invalid_grant", "code_verifier must be ASCII") from exc
        if not hmac.compare_digest(computed, rec.code_challenge):
            raise OAuthError("invalid_grant", "PKCE code_verifier mismatch")

        audience = rec.resource or default_audience
        token = issue_access_token(
            issuer=issuer,
            subject=rec.subject,
            audience=audience,
            client_id=rec.client_id,
            scope=rec.scope,
            signing_key=signing_key,
            ttl_s=self._token_ttl_s,
            now=int(self._time()),
        )
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": self._token_ttl_s,
            "scope": rec.scope,
        }


_DEFAULT_OAUTH_AS = OAuthAS()


def get_default_oauth_as() -> OAuthAS:
    return _DEFAULT_OAUTH_AS
