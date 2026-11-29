"""arifosmcp/runtime/principal_grants.py — principal read leases (H1, 2026-11-29).

A **grant** is the explicit, human-issued envelope that lets ONE principal's
documents be READ by sessions that hold that principal's capability.

Why this module exists
----------------------
2026-11-29: the kernel could ROUTE a filesystem read to A-FORGE but could not
READ a file itself. A second human ("Aisha") installing arifOS on her own agent
client had no path from *her folder* to *an answer*. This module supplies the
authority half of that path; ``arifosmcp/tools/principal_documents.py`` supplies
the read half.

Constitutional constraints (888-APEX HOLD 2026-11-29, conditions 1-6)
--------------------------------------------------------------------
* **F12 INJECTION** — authority must not be bound to a forgeable harness name.
  A grant is therefore bound to THREE things, all of which must match:
    1. ``tenant_id`` — a capability secret minted HERE (uuid4). The client
       presents it as ``tenant_id`` at ``arif_init`` (existing P0 MULTI-TENANT
       field, 2026-07-29) and the session record carries it. Not derivable from
       any harness name: on this host ``333-AGI`` canonicalizes to ``OPENCODE``,
       so an actor-scoped grant would admit every agent on that harness.
    2. ``installation_id`` — one per machine, minted HERE into a root-owned 0600
       file the KERNEL reads directly (the client never supplies it). A grant
       copied to another machine is therefore inert there.
    3. ``actor_ids`` — a NARROWING filter only, never the authenticator.
  A grant missing ``tenant_id`` or ``installation_id`` is refused in code.
* **F13 SOVEREIGN** — only a root-shell CLI issues or revokes a grant, and only
  against an existing VAULT999 authorization receipt (``--authorization``). The
  kernel only READS this store; no agent verb writes it, so a model can never
  widen its own envelope.
* **F1 AMANAH** — revocation must take effect on the NEXT read: no caching.
* **F2 TRUTH** — the store is validated, not trusted: wrong schema, untrusted
  owner, group/world-writable file, unknown or missing fields ⇒ deny-all.
* **F11 AUDIT** — every allow AND every deny emits a receipt (see
  ``principal_documents``); a silently-denied read is indistinguishable from a
  read that never happened.

Store schema (FROZEN at v1)
---------------------------
``/var/lib/arifos/principal_grants.json`` (root-owned, 0600)::

    {
      "schema": "arifos.principal_grants.v1",
      "installation_id": "<uuid4 hex>",
      "grants": [
        {
          "grant_id": "pg_<hex12>",
          "principal": "aisha",              # URI segment, human-readable
          "tenant_id": "<uuid4 hex>",        # capability secret (session tenant)
          "installation_id": "<uuid4 hex>",  # must equal the store installation
          "authorization": "<vault receipt id>",
          "roots": ["/abs/path/one"],        # read-only roots
          "ops": ["read"],                   # "read" only; anything else denied
          "actor_ids": [],                   # narrowing filter (may be empty)
          "expires": null,                   # ISO-8601 UTC or null
          "revoked": false,
          "issued_by": "F13",
          "issued_at": "2026-11-29T08:00:00Z",
          "note": ""
        }
      ]
    }

DITEMPA BUKAN DIBERI.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "arifos.principal_grants.v1"
STORE_ENV = "ARIFOS_PRINCIPAL_GRANTS"
INSTALL_ENV = "ARIFOS_INSTALLATION_ID"
DEFAULT_STORE = "/var/lib/arifos/principal_grants.json"
DEFAULT_INSTALL = "/var/lib/arifos/installation_id"
VAULT_DIRS = ("/root/VAULT999/RECEIPTS", "/root/AAA/VAULT999/receipts")

_PRINCIPAL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")

_GRANT_REQUIRED = {
    "grant_id",
    "principal",
    "tenant_id",
    "installation_id",
    "authorization",
    "roots",
    "ops",
    "revoked",
}
_GRANT_ALLOWED = _GRANT_REQUIRED | {
    "actor_ids",
    "expires",
    "issued_by",
    "issued_at",
    "note",
}


class GrantStoreError(Exception):
    """The store cannot be trusted. Callers must deny-all, never fall back."""


# ─────────────────────────────────────────────────────────────────────────────
# paths
# ─────────────────────────────────────────────────────────────────────────────


def store_path() -> Path:
    return Path(os.getenv(STORE_ENV) or DEFAULT_STORE)


def install_path() -> Path:
    return Path(os.getenv(INSTALL_ENV) or DEFAULT_INSTALL)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ─────────────────────────────────────────────────────────────────────────────
# installation identity (kernel-side, the client cannot forge it)
# ─────────────────────────────────────────────────────────────────────────────


def read_installation_id() -> str | None:
    """Return this machine's installation id, or None if absent/unsafe.

    Unsafe = not a regular file, group/world-writable, or owned by neither root
    nor the kernel uid. A tampered installation identity is indistinguishable
    from a forged one: fail closed.
    """
    path = install_path()
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None
    if st.st_uid not in (0, os.geteuid()):
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not _HEX32_RE.fullmatch(value or ""):
        return None
    return value


def mint_installation_id() -> str:
    """Create the installation identity (root CLI only). Returns the uuid4 hex."""
    path = install_path()
    value = uuid.uuid4().hex
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(value + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return value


# ─────────────────────────────────────────────────────────────────────────────
# store load / validation (fail-closed)
# ─────────────────────────────────────────────────────────────────────────────


def _store_is_trustworthy(path: Path) -> tuple[bool, str]:
    try:
        st = path.stat()
    except OSError:
        return False, "store_missing"
    if not stat.S_ISREG(st.st_mode):
        return False, "store_not_regular_file"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return False, "store_group_or_world_writable"
    if st.st_uid not in (0, os.geteuid()):
        return False, "store_owner_untrusted"
    return True, "ok"


def _validate_grant(raw: Any) -> dict[str, Any]:
    """Strict v1 grant validation. Raises GrantStoreError on any deviation."""
    if not isinstance(raw, dict):
        raise GrantStoreError("grant_not_object")
    unknown = set(raw) - _GRANT_ALLOWED
    if unknown:
        raise GrantStoreError(f"grant_unknown_fields:{sorted(unknown)}")
    missing = _GRANT_REQUIRED - set(raw)
    if missing:
        raise GrantStoreError(f"grant_missing_fields:{sorted(missing)}")

    grant_id = raw["grant_id"]
    principal = raw["principal"]
    tenant_id = raw["tenant_id"]
    installation_id = raw["installation_id"]
    authorization = raw["authorization"]
    roots = raw["roots"]
    ops = raw["ops"]

    if not isinstance(grant_id, str) or not grant_id.startswith("pg_"):
        raise GrantStoreError("grant_id_invalid")
    if not isinstance(principal, str) or not _PRINCIPAL_RE.fullmatch(principal):
        raise GrantStoreError("principal_invalid")
    if not isinstance(tenant_id, str) or not _HEX32_RE.fullmatch(tenant_id):
        # 888 condition 1: actor_id-only grants are refused in code.
        raise GrantStoreError("tenant_id_missing_actor_only_grant_refused")
    if not isinstance(installation_id, str) or not _HEX32_RE.fullmatch(installation_id):
        raise GrantStoreError("installation_id_missing")
    if not isinstance(authorization, str) or not authorization.strip():
        raise GrantStoreError("authorization_receipt_missing")
    if not isinstance(roots, list) or not roots:
        raise GrantStoreError("roots_invalid")
    for root in roots:
        if not isinstance(root, str) or not os.path.isabs(root):
            raise GrantStoreError("root_not_absolute")
    if not isinstance(ops, list) or not ops:
        raise GrantStoreError("ops_invalid")
    for op in ops:
        if op != "read":
            # The whole point of this surface is that it cannot mutate.
            raise GrantStoreError(f"op_not_permitted:{op}")
    if not isinstance(raw["revoked"], bool):
        raise GrantStoreError("revoked_invalid")
    actor_ids = raw.get("actor_ids") or []
    if not isinstance(actor_ids, list) or any(not isinstance(a, str) for a in actor_ids):
        raise GrantStoreError("actor_ids_invalid")
    return raw


def load_store(path: Path | None = None) -> dict[str, Any]:
    """Load and validate the grant store. Raises GrantStoreError (deny-all)."""
    p = path or store_path()
    ok, why = _store_is_trustworthy(p)
    if not ok:
        raise GrantStoreError(why)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GrantStoreError(f"store_unreadable:{type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise GrantStoreError("store_not_object")
    if data.get("schema") != SCHEMA:
        raise GrantStoreError("store_schema_mismatch")
    install_id = data.get("installation_id")
    if not isinstance(install_id, str) or not _HEX32_RE.fullmatch(install_id):
        raise GrantStoreError("store_installation_id_invalid")
    grants = data.get("grants")
    if not isinstance(grants, list):
        raise GrantStoreError("store_grants_not_list")
    data["grants"] = [_validate_grant(g) for g in grants]
    return data


def save_store(data: dict[str, Any], path: Path | None = None) -> None:
    """Atomic write, 0600. Root CLI only; the kernel never calls this."""
    p = path or store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    payload = json.dumps(data, indent=2, sort_keys=False) + "\n"
    tmp.write_text(payload, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


# ─────────────────────────────────────────────────────────────────────────────
# grant resolution — the single gate used by the read surface (F8: one gate)
# ─────────────────────────────────────────────────────────────────────────────


def _expired(grant: dict[str, Any], now: datetime) -> bool:
    expires = grant.get("expires")
    if not expires:
        return False
    try:
        when = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
    except ValueError:
        return True  # unparseable expiry = expired (fail closed)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return now >= when


def resolve_read_grant(
    principal: str,
    tenant_id: str | None,
    installation_id: str | None,
    actor_id: str | None,
    now: datetime | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve the one grant that authorises a read. Returns (grant, reason).

    ``reason`` is a stable code safe to echo to the caller: it never discloses
    whether another principal exists, nor any path or file name.
    """
    now = now or _utcnow()
    if not tenant_id:
        return None, "no_principal_capability"
    if not installation_id:
        return None, "no_installation_identity"
    try:
        data = load_store()
    except GrantStoreError:
        # Deliberately generic: store defects must not become an oracle.
        return None, "grant_store_unavailable"

    if not hmac.compare_digest(str(data["installation_id"]), str(installation_id)):
        return None, "installation_mismatch"

    for grant in data["grants"]:
        if grant["principal"] != principal:
            continue
        if grant["revoked"]:
            continue
        if _expired(grant, now):
            continue
        if "read" not in grant["ops"]:
            continue
        if not hmac.compare_digest(str(grant["tenant_id"]), str(tenant_id)):
            continue
        if not hmac.compare_digest(str(grant["installation_id"]), str(installation_id)):
            continue
        narrowing = grant.get("actor_ids") or []
        if narrowing and (not actor_id or actor_id not in narrowing):
            continue
        return grant, "ok"
    return None, "no_active_grant"


# ─────────────────────────────────────────────────────────────────────────────
# CLI — the only writer (F13/human act). Never invoked by the kernel.
# ─────────────────────────────────────────────────────────────────────────────


def _new_grant_id() -> str:
    return "pg_" + uuid.uuid4().hex[:12]


def find_authorization_receipt(receipt_id: str) -> str | None:
    """Return the path of a VAULT999 receipt naming ``receipt_id``, or None."""
    needle = receipt_id.strip()
    if not needle:
        return None
    for base in VAULT_DIRS:
        root = Path(base)
        if not root.is_dir():
            continue
        try:
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                if needle in path.name:
                    return str(path)
            for path in root.rglob("*.json"):
                try:
                    if needle in path.read_text(encoding="utf-8", errors="replace"):
                        return str(path)
                except OSError:
                    continue
        except OSError:
            continue
    return None


def _cmd_init_installation(args: argparse.Namespace) -> int:
    existing = read_installation_id()
    if existing and not args.force:
        print(f"installation_id present: {existing} (use --force to rotate)")
        return 0
    value = mint_installation_id()
    print(f"installation_id minted: {value}")
    return 0


def _cmd_grant(args: argparse.Namespace) -> int:
    principal = args.principal.strip().lower()
    if not _PRINCIPAL_RE.fullmatch(principal):
        print(f"invalid principal {principal!r} (a-z0-9._-, max 64)", file=sys.stderr)
        return 2

    # F13 condition: no sealed authorization receipt → no issuance.
    receipt = find_authorization_receipt(args.authorization)
    if not receipt:
        print(
            f"REFUSED: no VAULT999 receipt names authorization {args.authorization!r}.\n"
            "  A grant is a capability-issuance act; it needs a sealed authorization first.\n"
            f"  searched: {', '.join(VAULT_DIRS)}",
            file=sys.stderr,
        )
        return 4

    install_id = read_installation_id()
    if not install_id:
        install_id = mint_installation_id()
        print(f"installation_id minted: {install_id}")

    path = store_path()
    try:
        data = load_store(path)
    except GrantStoreError:
        data = {"schema": SCHEMA, "installation_id": install_id, "grants": []}
    if not hmac.compare_digest(str(data["installation_id"]), install_id):
        print(
            "REFUSED: store installation_id differs from this machine's; "
            "a copied store must not become authority here.",
            file=sys.stderr,
        )
        return 3

    roots = []
    for root in args.root:
        rp = os.path.realpath(root)
        if not os.path.isdir(rp):
            print(f"REFUSED: root is not a directory: {root}", file=sys.stderr)
            return 2
        roots.append(rp)

    tenant_id = args.tenant_id or uuid.uuid4().hex
    if not _HEX32_RE.fullmatch(tenant_id):
        print("REFUSED: --tenant-id must be 32 lowercase hex chars", file=sys.stderr)
        return 2

    grant = {
        "grant_id": _new_grant_id(),
        "principal": principal,
        "tenant_id": tenant_id,
        "installation_id": install_id,
        "authorization": args.authorization,
        "roots": roots,
        "ops": ["read"],
        "actor_ids": list(args.actor or []),
        "expires": args.expires,
        "revoked": False,
        "issued_by": args.issued_by,
        "issued_at": _iso(_utcnow()),
        "note": args.note or "",
    }
    data["grants"].append(grant)
    save_store(data, path)

    cred = {
        "principal": principal,
        "tenant_id": tenant_id,
        "grant_id": grant["grant_id"],
        "authorization": args.authorization,
        "note": "Pass tenant_id as tenant_id at arif_init. Keep this file 0600.",
    }
    if args.credential_out:
        out = Path(os.path.expanduser(args.credential_out))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(cred, indent=2) + "\n", encoding="utf-8")
        os.chmod(out, 0o600)
        print(f"credential written: {out} (0600)")

    print(json.dumps({**grant, "tenant_id": "<redacted>"}, indent=2))
    print(f"\nGRANTED: {principal} read-only on {roots}")
    print(f"tenant_id: {tenant_id}  (capability secret — store 0600, never paste in chat)")
    print(f"authorization receipt: {receipt}")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    path = store_path()
    try:
        data = load_store(path)
    except GrantStoreError as exc:
        print(f"REFUSED: store untrusted ({exc})", file=sys.stderr)
        return 3
    touched = 0
    for grant in data["grants"]:
        if args.grant_id and grant["grant_id"] != args.grant_id:
            continue
        if args.principal and grant["principal"] != args.principal.strip().lower():
            continue
        if not grant["revoked"]:
            grant["revoked"] = True
            touched += 1
    if not touched:
        print("no matching active grant", file=sys.stderr)
        return 1
    save_store(data, path)
    print(f"revoked {touched} grant(s). Next read denies.")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    try:
        data = load_store()
    except GrantStoreError as exc:
        print(f"store untrusted: {exc}", file=sys.stderr)
        return 3
    rows = []
    for g in data["grants"]:
        rows.append(
            {
                "grant_id": g["grant_id"],
                "principal": g["principal"],
                "roots": g["roots"],
                "ops": g["ops"],
                "actor_ids": g.get("actor_ids") or [],
                "expires": g.get("expires"),
                "revoked": g["revoked"],
                "issued_by": g.get("issued_by"),
                "authorization": g["authorization"],
            }
        )
    if args.json:
        print(json.dumps({"installation_id": data["installation_id"], "grants": rows}, indent=2))
    else:
        print(f"installation_id: {data['installation_id']}")
        for r in rows:
            state = "REVOKED" if r["revoked"] else "active"
            print(f"  {r['grant_id']}  {r['principal']:<20} {state:<8} {r['roots']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m arifosmcp.runtime.principal_grants",
        description="Principal read leases. Root CLI only — the kernel only reads.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init-installation", help="mint this machine's installation id")
    pi.add_argument("--force", action="store_true")
    pi.set_defaults(func=_cmd_init_installation)

    pg = sub.add_parser("grant", help="issue a read-only grant for one principal")
    pg.add_argument("--principal", required=True)
    pg.add_argument("--root", action="append", required=True, help="absolute dir (repeatable)")
    pg.add_argument("--authorization", required=True, help="VAULT999 authorization receipt id")
    pg.add_argument("--actor", action="append", help="narrowing actor_id filter (repeatable)")
    pg.add_argument("--tenant-id", help="capability secret (default: minted uuid4)")
    pg.add_argument("--expires", help="ISO-8601 UTC expiry, e.g. 2026-12-31T23:59:59Z")
    pg.add_argument("--issued-by", default="F13")
    pg.add_argument("--note", default="")
    pg.add_argument("--credential-out", help="write the 0600 client credential file here")
    pg.set_defaults(func=_cmd_grant)

    pr = sub.add_parser("revoke", help="revoke a grant (immediate, no cache)")
    pr.add_argument("--grant-id")
    pr.add_argument("--principal")
    pr.set_defaults(func=_cmd_revoke)

    pl = sub.add_parser("list", help="list grants (never prints tenant secrets)")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=_cmd_list)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
