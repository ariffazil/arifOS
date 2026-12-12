#!/usr/bin/env python3
"""tool_surface_diff — baseline diff of the arifOS tool surface, for CI.

WHY: scripts/check_tool_surface.py compares tool NAMES across README / envelope /
token / live. A tool that gains a parameter, loses a required flag, flips
public_exposed, or drops requires_auth is invisible to it. This is that layer.

The reviewer sees the delta's AUTHORITY, never the finding set:
  CAPABILITY  tool added/removed · param added/removed · required flag flip ·
              type change · enum widened/narrowed · additionalProperties loosened ·
              access / stage / lane / tier field changed
  OUTPUT      outputSchema changed (breaks readers)
  INFO        description changed — counted, not listed

Sources (static — no kernel needed, so it runs on a hosted runner):
  registry   arifosmcp/tool_registry.json            authority fields per tool
  public     public_registry.build_server_json()      advertised public tools + schemas
  internal   public_registry.build_internal_server_json()

  snapshot   write scripts/tool_surface_baseline.json from the current tree
  diff       compare the current tree to the baseline   (exit 2 = capability moved)

A legitimate surface change updates the baseline IN THE SAME PR; that file's diff
is what the human reviewer reads. Report-only until wired into a workflow.
"""
import argparse
import hashlib
import json
import os
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "arifosmcp" / "tool_registry.json"
DEFAULT_BASELINE = ROOT / "scripts" / "tool_surface_baseline.json"
LIVE_URL = "http://127.0.0.1:8088/tools"
AUTH_FIELDS = ("access", "stage", "lane", "canonical")
REG_AUTH = ("public_exposed", "requires_auth", "risk_tier", "irreversible")


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def _shape(schema):
    """Structural shape of a schema, prose stripped: what the tool accepts."""
    schema = schema or {}
    props = schema.get("properties") or {}
    out = {"additionalProperties": schema.get("additionalProperties", True), "params": {}, "required": sorted(schema.get("required") or [])}
    for name, p in props.items():
        if not isinstance(p, dict):
            out["params"][name] = {"type": [type(p).__name__], "enum": []}
            continue
        types = sorted({t for t in ([p.get("type")] if isinstance(p.get("type"), str) else p.get("type") or []) if t})
        enums = [str(e) for e in (p.get("enum") or [])]
        for alt in p.get("anyOf") or []:
            if isinstance(alt, dict):
                types += [alt["type"]] if alt.get("type") else []
                enums += [str(e) for e in (alt.get("enum") or [])]
        out["params"][name] = {"type": sorted(set(types)), "enum": sorted(set(enums))}
    return out


def normalise(tools):
    """tools: list of {name, description, inputSchema, outputSchema, *AUTH_FIELDS}."""
    surf = {}
    for t in tools:
        name = str(t["name"])
        if name in surf:
            raise SystemExit(f"ERROR: duplicate tool name across sources: {name}")
        inp = _shape(t.get("inputSchema"))
        surf[name] = {
            "auth": {k: t.get(k) for k in AUTH_FIELDS},
            "input": inp,
            "output_hash": _sha(t.get("outputSchema") or {}),
            "desc_hash": _sha(t.get("description") or ""),
        }
    return surf


def static_tools():
    """Build the full surface from the tree. No kernel, no network."""
    sys.path.insert(0, str(ROOT))
    tools = []
    reg = json.loads(REGISTRY.read_text())["tools"]
    for name, r in reg.items():
        tools.append({
            "name": f"registry:{name}",
            "access": "public=%s auth=%s irreversible=%s" % (r.get("public_exposed"), r.get("requires_auth"), r.get("irreversible")),
            "stage": r.get("stage"), "lane": r.get("lane"), "canonical": r.get("risk_tier"),
            "inputSchema": {"additionalProperties": False, "properties": {}},
            "outputSchema": {}, "description": "",
        })
    from arifosmcp.runtime import public_registry as _pr

    # Fail closed on the wrong tree: an editable install of another checkout must not answer.
    if not str(pathlib.Path(_pr.__file__).resolve()).startswith(str(ROOT)):
        raise SystemExit(f"ERROR: arifosmcp imported from outside the tree: {_pr.__file__}")
    from arifosmcp.runtime.public_registry import build_internal_server_json, build_server_json

    for prefix, doc in (("public", build_server_json()), ("internal", build_internal_server_json())):
        for t in doc.get("tools") or []:
            t = dict(t)
            t["name"] = f"{prefix}:{t['name']}"
            t.setdefault("access", "n/a"); t.setdefault("stage", "n/a"); t.setdefault("lane", "n/a"); t.setdefault("canonical", "n/a")
            tools.append(t)
    return tools


def fetch_live(url, token=None):
    import urllib.request
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["tools"]


def classify(base, cur):
    cap, outp, info = [], [], 0
    for name in sorted(set(base) - set(cur)):
        cap.append(f"REMOVED tool {name}")
    for name in sorted(set(cur) - set(base)):
        cap.append(f"ADDED tool {name}")
    for name in sorted(set(base) & set(cur)):
        b, c = base[name], cur[name]
        for k in AUTH_FIELDS:
            if b["auth"].get(k) != c["auth"].get(k):
                cap.append(f"{k.upper()} {name}: {b['auth'].get(k)} -> {c['auth'].get(k)}")
        bi, ci = b["input"], c["input"]
        if bi["additionalProperties"] != ci["additionalProperties"]:
            how = "LOOSENED" if (ci["additionalProperties"] and not bi["additionalProperties"]) else "TIGHTENED"
            cap.append(f"{how} {name}: additionalProperties {bi['additionalProperties']} -> {ci['additionalProperties']}")
        for p in sorted(set(bi["params"]) - set(ci["params"])):
            cap.append(f"REMOVED param {name}.{p}")
        for p in sorted(set(ci["params"]) - set(bi["params"])):
            cap.append(f"ADDED param {name}.{p} ({'/'.join(ci['params'][p]['type']) or '?'})")
        for p in sorted(set(bi["params"]) & set(ci["params"])):
            bp, cp = bi["params"][p], ci["params"][p]
            if bp["type"] != cp["type"]:
                cap.append(f"TYPE {name}.{p}: {'/'.join(bp['type']) or '?'} -> {'/'.join(cp['type']) or '?'}")
            bs, cs = set(bp["enum"]), set(cp["enum"])
            if bs != cs:
                tag = "ENUM-WIDENED" if bs < cs else "ENUM-NARROWED" if cs < bs else "ENUM-CHANGED"
                cap.append(f"{tag} {name}.{p}: -{sorted(bs - cs)} +{sorted(cs - bs)}")
        br, cr = set(bi["required"]), set(ci["required"])
        cap += [f"REQUIRED-OFF {name}.{p} (now optional)" for p in sorted(br - cr)]
        cap += [f"REQUIRED-ON {name}.{p}" for p in sorted(cr - br)]
        if b["output_hash"] != c["output_hash"]:
            outp.append(f"OUTPUT-SCHEMA {name} changed")
        if b["desc_hash"] != c["desc_hash"]:
            info += 1
    return cap, outp, info


def current_surface(source, url, token):
    if source == "static":
        return normalise(static_tools())
    if source == "file":
        return normalise(json.loads(pathlib.Path(url).read_text())["tools"])
    return normalise(fetch_live(url, token))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["snapshot", "diff"])
    ap.add_argument("--source", choices=["static", "live", "file"], default="static")
    ap.add_argument("--url", default=LIVE_URL, help="live URL or file path (source=file)")
    ap.add_argument("--token", default=None)
    ap.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    ap.add_argument("--max-lines", type=int, default=30)
    a = ap.parse_args(argv)
    baseline = pathlib.Path(a.baseline)
    try:
        cur = current_surface(a.source, a.url, a.token)
        if a.command == "snapshot":
            tmp = baseline.with_suffix(".tmp")
            tmp.write_text(json.dumps({"source": a.source, "tools": cur}, indent=1, sort_keys=True) + "\n")
            os.replace(tmp, baseline)
            print(f"baseline written: {len(cur)} entries -> {baseline}")
            return 0
        base = json.loads(baseline.read_text())["tools"]
        if isinstance(base, list):  # a raw tools list is also accepted
            base = normalise(base)
    except SystemExit:
        raise
    except Exception as e:  # fail closed: an unreadable surface is not a clean diff
        print(f"ERROR: {type(e).__name__}: {e}")
        return 1
    cap, outp, info = classify(base, cur)
    print(f"examined: baseline={len(base)} current={len(cur)} | capability={len(cap)} output={len(outp)} description-changed={info}")
    for line in cap[: a.max_lines]:
        print("CAPABILITY", line)
    if len(cap) > a.max_lines:
        print(f"CAPABILITY ... {len(cap) - a.max_lines} more")
    for line in outp[: a.max_lines]:
        print("OUTPUT", line)
    if cap:
        print("VERDICT: CAPABILITY BOUNDARY MOVED — if intended, re-run `snapshot` and make the reviewer read that file's diff")
    else:
        print("VERDICT: no capability change")
    return 2 if cap else 0


if __name__ == "__main__":
    sys.exit(main())
