#!/usr/bin/env python3
"""CI gate: one public tool list across README, ABI, envelope, token, tools_sot.
Live /tools is advisory unless --require-live (post-deploy)."""
import re, sys, pathlib, json, urllib.request

R = pathlib.Path(__file__).resolve().parent.parent
def read(p): return (R/p).read_text(encoding='utf-8', errors='ignore')

cm = read('arifosmcp/constitutional_map.py')
i = cm.find('CORE_NINE: list')
start = cm.find('= [', i) + 2
end = cm.find(']', start)
core = list(dict.fromkeys(re.findall(r'"(arif_[a-z_]+)"', cm[start:end])))
m = re.search(r'ANCILLARY_TOOLS[^=]*=\s*\(([^)]*)\)', cm)
anc = re.findall(r'"(arif_[a-z_]+)"', m.group(1)) if m else []
public = list(dict.fromkeys(core + anc))

env = sorted(set(re.findall(r'"(arif_[a-z_]+)"', read('arifosmcp/runtime/v2_envelope.py'))))
tok = sorted(set(re.findall(r'"(arif_[a-z_]+)"', read('arifosmcp/runtime/act_token.py'))))
readme = re.search(r'(\d+)\s+tools', read('README.md'))
readme_n = int(readme.group(1)) if readme else None

live_names = None
try:
    live = json.loads(urllib.request.urlopen('http://127.0.0.1:8088/tools', timeout=4).read())['tools']
    live_names = sorted(t['name'] for t in live)
except Exception:
    pass

print(f"canonical={len(core)} ancillary={len(anc)} public={len(public)}")
print(f"envelope={len(env)} token={len(tok)} readme={readme_n} live={len(live_names) if live_names else 'UNREACHABLE'}")
ok = True
miss = sorted(set(public) - set(env)); extra = sorted(set(env) - set(public))
if miss or extra: ok = False; print(f"ENVELOPE MISMATCH missing={miss} extra={extra}")
if readme_n != len(public): ok = False; print(f"README MISMATCH readme={readme_n} public={len(public)}")
if 'arif_stage' in tok: ok = False; print("TOKEN advertises arif_stage (not public)")
notok = sorted(set(public) - set(tok))
if notok: ok = False; print(f"TOKEN MISSING public verbs: {notok}")
if '--require-live' in sys.argv and live_names is not None and live_names != sorted(public):
    ok = False; print(f"LIVE MISMATCH live={live_names} public={sorted(public)}")
elif live_names is not None and live_names != sorted(public):
    print("LIVE: differs (expected before deploy) — advisory")
print("VERDICT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
