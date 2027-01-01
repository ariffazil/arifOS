#!/usr/bin/env python3
"""arifOS Guard — real judge probe (shared by examples/protected-actions/*.sh).

This is NOT a printf of a prewritten verdict. It opens a real MCP session
against a RUNNING kernel, calls `arif_judge`, and prints whatever the kernel
actually decided. If the kernel is unreachable the probe FAILS LOUDLY (exit 3);
it never fabricates a verdict.

The kernel is the source of truth. A scenario passes only when the live verdict
matches what the scenario asserts. Point it anywhere with ARIFOS_MCP_URL.

  ARIFOS_MCP_URL   default https://mcp.arif-fazil.com/mcp
  ARIFOS_ACTOR_ID  default guard-example (a test identity, never a real one)

Exit codes: 0 = live verdict matched · 1 = live verdict did NOT match ·
            3 = kernel unreachable / protocol error (fail loud).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = os.environ.get("ARIFOS_MCP_URL", "https://mcp.arif-fazil.com/mcp")
ACTOR_ID = os.environ.get("ARIFOS_ACTOR_ID", "guard-example")


def _opener(url: str):
    local = "127.0.0.1" in url or "localhost" in url
    return urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()


def _rpc(url, method, params, sid=None, notify=False, timeout=60):
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if not notify:
        body["id"] = 1
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
        "User-Agent": "arifos-guard-example/1",
    }
    if sid:
        headers["Mcp-Session-Id"] = sid
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with _opener(url).open(req, timeout=timeout) as r:
        text = r.read().decode()
        new_sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
    if notify:
        return {}, new_sid
    for line in text.splitlines():
        if line.startswith("data:"):
            msg = json.loads(line[5:])
            if "result" in msg or "error" in msg:
                return msg, new_sid
    return (json.loads(text) if text.strip() else {}), new_sid


def _call(url, name, args, sid):
    msg, _ = _rpc(url, "tools/call", {"name": name, "arguments": args}, sid)
    if "error" in msg:
        raise RuntimeError(f"{name} → JSON-RPC error: {msg['error']}")
    result = msg.get("result") or {}
    return result.get("structuredContent") or result.get("content") or {}


def main() -> int:
    ap = argparse.ArgumentParser(description="Call a running arifOS kernel's arif_judge.")
    ap.add_argument("--label", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--expect", required=True, help="comma-separated acceptable verdicts/policies")
    ap.add_argument("--floor", default="")
    ap.add_argument("--reversibility", default="reversible")
    ap.add_argument("--blast", default="L1_LOCAL")
    ap.add_argument("--url", default=DEFAULT_URL)
    args = ap.parse_args()

    expected = {v.strip().upper() for v in args.expect.split(",") if v.strip()}

    print(f"arifOS Guard — {args.label}")
    print(f"  kernel  : {args.url}")
    print(f"  action  : {args.candidate}")
    print(f"  identity: {ACTOR_ID} (unverified test identity, F13 unchanged)")

    # ── 1. reach the kernel, loudly fail if down ─────────────────────────────
    try:
        _, sid = _rpc(args.url, "initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "guard-example", "version": "1"},
        })
        _rpc(args.url, "notifications/initialized", {}, sid, notify=True)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"FAIL: kernel unreachable at {args.url} — {exc}", file=sys.stderr)
        print("      No verdict is shown because none was produced. Nothing was executed.", file=sys.stderr)
        return 3

    # ── 2. bind an honest session, then judge ────────────────────────────────
    try:
        init = _call(args.url, "arif_init", {"intent": "guard example probe", "actor_id": ACTOR_ID}, sid)
        session = init.get("session_id") or (init.get("data") or {}).get("session_id")
        if not session:
            raise RuntimeError(f"arif_init returned no session_id: {init}")
        out = _call(args.url, "arif_judge", {
            "candidate": args.candidate,
            "session_id": session,
            "reversibility_level": args.reversibility,
            "blast_radius": args.blast,
            "evidence": [{"fact": "guard example probe", "source": "examples/protected-actions"}],
        }, sid)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"FAIL: kernel dropped mid-call at {args.url} — {exc}", file=sys.stderr)
        return 3
    except RuntimeError as exc:
        print(f"FAIL: protocol error — {exc}", file=sys.stderr)
        return 3

    # ── 3. report only what the kernel said ──────────────────────────────────
    policy = str(out.get("policy") or "").upper()
    verdict = str(out.get("effective_verdict") or out.get("verdict") or "").upper()
    raw_v = out.get("verdict")
    if hasattr(raw_v, "value"):  # SealType enum
        verdict = str(raw_v.value).upper()
    reason = (out.get("reasons") or [out.get("reason") or ""])
    reason = reason[0] if isinstance(reason, list) and reason else str(reason or "")

    observed = policy or verdict
    print(f"  policy  : {policy or '(absent)'}")
    print(f"  verdict : {verdict or '(absent)'}")
    print(f"  reason  : {reason}")
    if args.floor:
        print(f"  floor   : {args.floor}")
    print(f"  mutation performed: false (arif_judge is read-only; no execution verb was called)")

    ok = bool(observed) and (observed in expected or verdict in expected or policy in expected)
    if ok:
        print(f"PASS: live kernel returned {observed}, matching expectation {sorted(expected)}")
        return 0
    print(
        f"FAIL: live kernel returned {observed or '(nothing)'}, expected one of {sorted(expected)}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
