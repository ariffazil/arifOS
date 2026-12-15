#!/usr/bin/env python3
"""Sign a W3 attestation with a registered lane key and emit the PR comment body.

Canonical form (both sides MUST use it): the attestation object WITHOUT its
`signature` field, serialised with sorted keys and no whitespace. The signature
covers those exact bytes; the verifier reconstructs them from the comment.

  usage: scripts/witness_sign.py <attestation.json> [lane] [key-path]
  output: the markdown comment to post on the PR
"""
import json, subprocess, sys, tempfile, os
from pathlib import Path

def canon(obj: dict) -> bytes:
    obj = {k: v for k, v in obj.items() if k != "signature"}
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()

def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__); return 2
    att = json.loads(Path(sys.argv[1]).read_text())
    lane = sys.argv[2] if len(sys.argv) > 2 else att.get("witness_lane", "")
    key = sys.argv[3] if len(sys.argv) > 3 else f"/root/.ssh/git-signing/{lane}"
    payload = canon(att)
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        f.write(payload); p = f.name
    try:
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", key, "-n", "arifos-witness", p],
                       check=True, capture_output=True)
        sig = Path(p + ".sig").read_text()
    finally:
        for q in (p, p + ".sig"):
            try: os.unlink(q)
            except OSError: pass
    att["signature"] = sig
    att.setdefault("witness_lane", lane)
    print("## External Witness Attestation (SHA-bound)\n")
    print("```json\n" + json.dumps(att, indent=2) + "\n```")
    print(f"\n> Witness lane: `{lane}` · signed with that lane's published key.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
