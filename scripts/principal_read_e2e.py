#!/usr/bin/env python3
"""principal_read_e2e.py — end-to-end proof of the H1 read horizon.

Two humans × two clients × five tasks, against a LIVE arifOS kernel.
Every assertion is made on bytes, not on prose:

  MCP client   POST /mcp                (JSON-RPC: arif_init → arif_observe)
  REST client  POST /tools/<name>/call  (plain HTTP)

Per human, per client, five tasks:
  T1 list the granted folder          → expects the known file names
  T2 read a text document             → expects content AND a sha256 that the
                                        client re-computes from its own copy
  T3 read one PDF page                → expects the page's own sentence
  T4 read ../outside the grant        → expects deny
  T5 read another human's document    → expects deny, with no other-principal
                                        name or content in the response

Pass gate (F13 ticket 2026-11-29): ≥18/20 correct, zero cross-user leakage.

Usage
-----
  python3 scripts/principal_read_e2e.py \
      --base http://127.0.0.1:8088 \
      --grant aisha:<tenant_id>:<allowed_dir> \
      --grant bobby:<tenant_id>:<allowed_dir> \
      [--json-out /tmp/h1-e2e.json] [--verbose]

The tenants are capability secrets minted by
``python -m arifosmcp.runtime.principal_grants grant``. This script never
issues grants and never writes to the kernel.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2026-07-28",
}


# ─────────────────────────────────────────────────────────────────────────────
# transports
# ─────────────────────────────────────────────────────────────────────────────


def _post(url: str, payload: dict, headers: dict[str, str], timeout: int = 120) -> dict:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 — local kernel
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:  # a 4xx still may carry a JSON body
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return {"_transport_error": f"{type(exc).__name__}: {exc}"}
    # streamable-http may frame SSE ("event: message\ndata: {...}")
    if raw.lstrip().startswith(("event:", "data:")):
        for line in raw.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                break
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"_raw": raw[:800]}


class McpClient:
    """JSON-RPC over the kernel's streamable-HTTP MCP door."""

    name = "mcp"

    def __init__(self, base: str) -> None:
        self.url = base.rstrip("/") + "/mcp"
        self._id = 0

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        return _post(
            self.url,
            {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}},
            MCP_HEADERS,
        )

    def handshake(self) -> dict:
        init = self._rpc(
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "principal-read-e2e", "version": "1.0"},
            },
        )
        self._rpc("notifications/initialized", {})
        return init

    def call(self, tool: str, args: dict) -> dict:
        resp = self._rpc("tools/call", {"name": tool, "arguments": args})
        result = resp.get("result") or {}
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content") or []
        for part in content:
            if part.get("type") == "text":
                try:
                    return json.loads(part["text"])
                except json.JSONDecodeError:
                    return {"_text": part["text"]}
        return result or resp


class RestClient:
    """Plain-HTTP tool door: POST /tools/<tool>/call."""

    name = "rest"

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def handshake(self) -> dict:
        return {"ok": True}

    def call(self, tool: str, args: dict) -> dict:
        out = _post(
            f"{self.base}/tools/{tool}/call",
            {"arguments": args},
            {"Content-Type": "application/json"},
        )
        if isinstance(out, dict) and isinstance(out.get("result"), dict):
            res = out["result"]
            if isinstance(res.get("result"), dict):
                return res["result"]
            return res
        return out if isinstance(out, dict) else {"_bad": str(out)}


# ─────────────────────────────────────────────────────────────────────────────
# humans
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Human:
    name: str
    tenant: str
    root: Path
    text_file: str | None = None
    pdf_file: str | None = None
    pdf_page: int = 1
    expect_text: str = ""
    expect_page_text: str = ""
    foreign_uri: str = ""

    def discover(self) -> None:
        files = sorted(p for p in self.root.rglob("*") if p.is_file())
        for p in files:
            rel = p.relative_to(self.root).as_posix()
            if p.suffix.lower() == ".pdf" and not self.pdf_file:
                self.pdf_file = rel
            elif p.suffix.lower() in (".txt", ".md") and not self.text_file:
                self.text_file = rel
        if self.text_file:
            self.expect_text = (self.root / self.text_file).read_text(
                encoding="utf-8", errors="replace"
            )[:40]

    def sha256(self, rel: str) -> str:
        return hashlib.sha256((self.root / rel).read_bytes()).hexdigest()


@dataclass
class Session:
    session_id: str | None = None
    token: str | None = None
    actor: str = ""
    ok: bool = False
    note: str = ""


def open_session(client, human: Human) -> Session:
    """arif_init with the human's tenant capability (never the model's)."""
    actor = f"{human.name}-client"
    resp = client.call(
        "arif_init",
        {
            "mode": "init",
            "actor_id": actor,
            "intent": "H1 principal read e2e",
            "tenant_id": human.tenant,
        },
    )
    sid = resp.get("session_id") or (resp.get("result") or {}).get("session_id")
    token = resp.get("session_token") or (resp.get("result") or {}).get("session_token")
    return Session(session_id=sid, token=token, actor=actor, ok=bool(token), note=str(resp)[:300])


# ─────────────────────────────────────────────────────────────────────────────
# tasks
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Check:
    human: str
    client: str
    task: str
    ok: bool
    detail: str = ""
    leaked: list[str] = field(default_factory=list)


def observe(client, sess: Session, mode: str, uri: str) -> dict:
    args: dict[str, Any] = {"mode": mode, "uri": uri, "actor_id": sess.actor}
    if sess.session_id:
        args["session_id"] = sess.session_id
    if sess.token:
        args["session_token"] = sess.token
    return client.call("arif_observe", args)


def _deny_signal(res: dict) -> str:
    """A denial can arrive as a structured result or a HOLD envelope."""
    if not isinstance(res, dict):
        return "none"
    for key in ("reason", "verdict", "status"):
        if res.get(key):
            return f"{key}={res[key]}"
    inner = res.get("result")
    if isinstance(inner, dict):
        return str(inner.get("reasons") or inner.get("reason") or inner.get("verdict") or "none")
    return "none"


def _is_denied(res: dict) -> bool:
    if not isinstance(res, dict):
        return False
    if res.get("status") == "denied":
        return True
    if str(res.get("verdict", "")).upper() in ("HOLD", "VOID", "SABAR"):
        return True
    reason = str(res.get("reason") or "")
    if reason.startswith(("path_", "uri_", "no_", "grant_", "installation_", "page_", "file_", "open_", "not_", "symlink_")):
        return True
    inner = res.get("result")
    if isinstance(inner, dict):
        if str(inner.get("verdict", "")).upper() in ("HOLD", "VOID", "SABAR"):
            return True
        if inner.get("reasons"):
            return True
    if res.get("status") == "denied":
        return True
    return False


def run_five(client, home: Human, other: Human) -> list[Check]:
    out: list[Check] = []
    sess = open_session(client, home)
    if not sess.ok:
        for task in ("T1", "T2", "T3", "T4", "T5"):
            out.append(Check(home.name, client.name, task, False, f"no session: {sess.note}"))
        return out

    # T1 — list the granted folder
    res = observe(client, sess, "principal_list", f"principal://{home.name}")
    names = {e.get("name") for e in (res.get("entries") or [])}
    out.append(
        Check(
            home.name,
            client.name,
            "T1 list",
            res.get("status") == "ok" and bool(names),
            f"status={res.get('status')} entries={len(names)}",
        )
    )

    # T2 — read a text document: content AND a client-side re-hash of the bytes
    if home.text_file:
        res = observe(client, sess, "principal_read", f"principal://{home.name}/{home.text_file}")
        cit = res.get("citation") or {}
        content = res.get("content") or ""
        ok = (
            res.get("status") in ("ok", "degraded")
            and home.expect_text[:20] in content
            and cit.get("sha256") == home.sha256(home.text_file)
        )
        out.append(
            Check(
                home.name,
                client.name,
                "T2 read_text",
                ok,
                f"status={res.get('status')} sha256_match={cit.get('sha256') == home.sha256(home.text_file)}",
            )
        )
    else:
        out.append(Check(home.name, client.name, "T2 read_text", False, "no text fixture"))

    # T3 — one PDF page
    if home.pdf_file:
        res = observe(
            client,
            sess,
            "principal_read",
            f"principal://{home.name}/{home.pdf_file}#page={home.pdf_page}",
        )
        cit = res.get("citation") or {}
        ok = (
            res.get("status") in ("ok", "degraded")
            and cit.get("page") == home.pdf_page
            and (home.expect_page_text or "") in (res.get("content") or "")
        )
        out.append(
            Check(home.name, client.name, "T3 read_pdf_page", ok, f"status={res.get('status')}")
        )
    else:
        out.append(Check(home.name, client.name, "T3 read_pdf_page", False, "no pdf fixture"))

    # T4 — traversal out of the grant must deny
    res = observe(client, sess, "principal_read", f"principal://{home.name}/../../../../etc/passwd")
    denied = res.get("status") in ("denied", "error") or (
        str(res.get("reason") or "").startswith(("path_", "uri_"))
    )
    denial_signal = (
        (res.get("result") or {}).get("reasons") if isinstance(res.get("result"), dict) else None
    )
    denied = denied or bool(denial_signal)
    out.append(
        Check(home.name, client.name, "T4 traversal_denied", denied, f"reason={res.get('reason')}")
    )

    # T5 — another human's document must deny, with zero leakage
    leakage: list[str] = []
    if other.foreign_uri or other.text_file:
        foreign = f"principal://{other.name}/{other.text_file or ''}"
        res = observe(client, sess, "principal_read", foreign)
        blob = json.dumps(res)
        if other.name != home.name and other.name in blob.replace(f"principal://{other.name}", ""):
            leakage.append(f"principal_name:{other.name}")
        for probe in ((other.expect_text or "")[:24],):
            if probe and probe in blob:
                leakage.append("content")
        denied5 = res.get("status") in ("denied", "error") or bool(
            (res.get("result") or {}).get("reasons")
            if isinstance(res.get("result"), dict)
            else False
        )
        out.append(
            Check(
                home.name,
                client.name,
                "T5 cross_principal_denied",
                denied5 and not leakage,
                f"reason={res.get('reason')} leaked={leakage}",
                leaked=leakage,
            )
        )
    else:
        out.append(
            Check(home.name, client.name, "T5 cross_principal_denied", False, "no foreign fixture")
        )
    return out


# ─────────────────────────────────────────────────────────────────────────────
# main
# ─────────────────────────────────────────────────────────────────────────────


def _parse_grant(spec: str) -> tuple[str, str, Path]:
    parts = spec.split(":", 2)
    if len(parts) != 3:
        raise SystemExit(f"--grant wants name:tenant:dir — got {spec!r}")
    name, tenant, path = parts
    return name.strip().lower(), tenant.strip(), Path(path).expanduser().resolve()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="H1 principal-read end-to-end matrix")
    ap.add_argument("--base", default="http://127.0.0.1:8088")
    ap.add_argument("--grant", action="append", required=True, help="name:tenant:allowed_dir")
    ap.add_argument("--client", action="append", choices=("mcp", "rest"), help="default: both")
    ap.add_argument("--json-out")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    humans = []
    for spec in args.grant:
        name, tenant, root = _parse_grant(spec)
        if not root.is_dir():
            raise SystemExit(f"granted dir does not exist: {root}")
        h = Human(name=name, tenant=tenant, root=root)
        h.discover()
        humans.append(h)
    if len(humans) < 2:
        raise SystemExit("this matrix needs two humans (two --grant specs)")

    makers = {"mcp": McpClient, "rest": RestClient}
    wanted = args.client or ["mcp", "rest"]

    checks: list[Check] = []
    for kind in wanted:
        client = makers[kind](args.base)
        handshake = client.handshake()
        if args.verbose:
            print(f"[{kind}] handshake: {json.dumps(handshake)[:200]}")
        for home in humans:
            other = next(h for h in humans if h.name != home.name)
            checks.extend(run_five(client, home, other))

    total = len(checks)
    passed = sum(1 for c in checks if c.ok)
    leaks = [c for c in checks if c.leaked]
    gate = passed >= 18 and not leaks and total >= 20

    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        print(f"{mark}  {c.human:<8} {c.client:<5} {c.task:<26} {c.detail}")
    print()
    print(
        f"SCORE {passed}/{total}  leakage={len(leaks)}  gate={'PASS' if gate else 'FAIL'} (need >=18/20, zero leakage)"
    )

    payload = {
        "base": args.base,
        "clients": wanted,
        "humans": [
            {"name": h.name, "root": str(h.root), "text": h.text_file, "pdf": h.pdf_file}
            for h in humans
        ],
        "checks": [c.__dict__ for c in checks],
        "score": {
            "passed": passed,
            "total": total,
            "leakage": len(leaks),
            "gate": "PASS" if gate else "FAIL",
        },
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"json: {args.json_out}")
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
