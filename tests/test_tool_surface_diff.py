#!/usr/bin/env python3
"""Exit-0 check for scripts/tool_surface_diff.py. Each case fails for one named reason.
Run: python tests/test_tool_surface_diff.py   (no pytest needed)"""
import copy
import json
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
import tool_surface_diff as m  # noqa: E402

T = {
    "name": "t_a", "access": "public=False auth=True irreversible=False", "stage": "888", "lane": "ASI", "canonical": "high",
    "description": "does a",
    "inputSchema": {"additionalProperties": False, "properties": {"x": {"type": "string", "enum": ["p", "q"]}, "y": {"type": "string"}}, "required": ["x"]},
    "outputSchema": {"type": "object"},
}
U = copy.deepcopy(T)
U.update(name="t_b", description="does b")


def run(mutate, want):
    base = m.normalise([copy.deepcopy(T), copy.deepcopy(U)])
    cur = [copy.deepcopy(T), copy.deepcopy(U)]
    mutate(cur)
    cap, outp, info = m.classify(base, m.normalise(cur))
    joined = "\n".join(cap + outp)
    missing = [w for w in want if w not in joined]
    print(("PASS" if not missing else "FAIL"), (want[0] if want else "no capability change"), "" if not missing else f"missing {missing} in:\n{joined}")
    return not missing


def drop_a(ts):
    ts.pop(0)


def add_c(ts):
    ts.append(dict(copy.deepcopy(T), name="t_c"))


def add_param(ts):
    ts[0]["inputSchema"]["properties"].update(z={"type": "integer"})


def drop_param(ts):
    ts[0]["inputSchema"]["properties"].pop("y")


def req_off(ts):
    ts[0]["inputSchema"].update(required=[])


def req_on(ts):
    ts[0]["inputSchema"].update(required=["x", "y"])


def retype(ts):
    ts[0]["inputSchema"]["properties"]["y"].update(type="integer")


def enum_widen(ts):
    ts[0]["inputSchema"]["properties"]["x"].update(enum=["p", "q", "r"])


def loosen(ts):
    ts[0]["inputSchema"].update(additionalProperties=True)


def access(ts):
    ts[0].update(access="public=True auth=True irreversible=False")


def stage(ts):
    ts[0].update(stage="000")


def out_schema(ts):
    ts[0].update(outputSchema={"type": "array"})


def prose_only(ts):
    ts[0]["description"] = "does a, reworded"


CASES = [
    (drop_a, ["REMOVED tool t_a"]),
    (add_c, ["ADDED tool t_c"]),
    (add_param, ["ADDED param t_a.z (integer)"]),
    (drop_param, ["REMOVED param t_a.y"]),
    (req_off, ["REQUIRED-OFF t_a.x (now optional)"]),
    (req_on, ["REQUIRED-ON t_a.y"]),
    (retype, ["TYPE t_a.y: string -> integer"]),
    (enum_widen, ["ENUM-WIDENED t_a.x: -[] +['r']"]),
    (loosen, ["LOOSENED t_a: additionalProperties False -> True"]),
    (access, ["ACCESS t_a: public=False auth=True irreversible=False -> public=True auth=True irreversible=False"]),
    (stage, ["STAGE t_a: 888 -> 000"]),
    (out_schema, ["OUTPUT-SCHEMA t_a changed"]),
]

results = [run(f, w) for f, w in CASES]
cap, outp, info = m.classify(m.normalise([T, U]), m.normalise([copy.deepcopy(T), copy.deepcopy(U)]))
results.append(run(prose_only, []) and info == 0)
print(("PASS" if results[-1] else "FAIL"), "description-only change -> 0 capability, 0 output (counted as info)")

# CLI: identical surface exits 0, a moved surface exits 2, a missing surface exits 1 (fail closed).
cli_ok = True
with tempfile.TemporaryDirectory() as d:
    base = pathlib.Path(d) / "base.json"
    json.dump({"tools": [T, U]}, open(base, "w"))
    same = pathlib.Path(d) / "same.json"
    json.dump({"tools": [copy.deepcopy(T), copy.deepcopy(U)]}, open(same, "w"))
    moved = pathlib.Path(d) / "moved.json"
    json.dump({"tools": [copy.deepcopy(U)]}, open(moved, "w"))
    script = str(pathlib.Path(m.__file__ or pathlib.Path(__file__).resolve().parent.parent / "scripts" / "tool_surface_diff.py"))
    r0 = subprocess.run([sys.executable, script, "diff", "--source", "file", "--url", str(same), "--baseline", str(base)], capture_output=True, text=True)
    r2 = subprocess.run([sys.executable, script, "diff", "--source", "file", "--url", str(moved), "--baseline", str(base)], capture_output=True, text=True)
    r1 = subprocess.run([sys.executable, script, "diff", "--source", "file", "--url", str(base.parent / "nope.json"), "--baseline", str(base)], capture_output=True, text=True)
    cli_ok = r0.returncode == 0 and r2.returncode == 2 and "REMOVED tool t_a" in r2.stdout and r1.returncode == 1
    print(("PASS" if cli_ok else "FAIL"), f"CLI exits identical={r0.returncode} moved={r2.returncode} unreadable={r1.returncode}")

sys.exit(0 if all(results) and cli_ok else 1)
