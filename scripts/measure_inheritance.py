#!/usr/bin/env python3
"""
measure_inheritance.py — measure the consequence-INHERITANCE chain, not its storage.

WHY THIS EXISTS
---------------
arifOS stores consequences: every governed act appends a row to `governed_events`
(/var/lib/arifos/apex_metrics.db) and every SEAL appends to VAULT999. Storage was
never the open question. The open question is TRANSMISSION — does a recorded
consequence change a LATER decision?

This instrument measures that chain link by link and refuses to report a number it
cannot measure. Where a link is ABSENT or a metric is UNKNOWN, it says so.

THE METRIC (proposed north star, NOT yet measurable at federation scale)
------------------------------------------------------------------------
    CSI = (decisions altered by an inherited consequence)
         / (applicable inherited consequences)

CSI is not a new invention: the identical ratio already exists in-tree as
`compute_scar_effectiveness(prevented_repeat_failures, prior_sealed_failure_modes)`
— tests/agentic_conformance/metrics.py — where it is proven only against in-memory
mock agents (that suite is explicitly sandbox: "Test agents are in-memory and
ephemeral"). At federation scale the numerator has no signal yet, so this script
reports CSI as UNKNOWN and names exactly which signal is missing.

READ-ONLY BY CONSTRUCTION. The SQLite stores are opened `mode=ro` (no write path
exists here), and the arifFlow surfaces read are read-only query endpoints — but
they are called with HTTP POST, because POST is the verb those endpoints accept.
POST here is a read, not a mutation: nothing is ingested, written or sealed.

Usage:
    python3 scripts/measure_inheritance.py            # human table
    python3 scripts/measure_inheritance.py --json     # machine-readable
    python3 scripts/measure_inheritance.py --ariflow http://127.0.0.1:7073

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from typing import Any

DEFAULT_DB = "/var/lib/arifos/apex_metrics.db"
DEFAULT_SCAR = "/opt/arifos/app/static/scar.json"
DEFAULT_ARIFLOW = "http://127.0.0.1:7073"
TIMEOUT_S = 8

# ── The chain, as designed. Status is MEASURED per run, never asserted. ──────
CHAIN_SPEC: list[dict[str, str]] = [
    {
        "link": "scar_store",
        "name": "Institutional scar store",
        "owner": "arifOS",
        "expects": "static/scar.json holds sealed failure patterns with severity + constraint",
    },
    {
        "link": "judge_scar_recall",
        "name": "Judge recalls prior scars before adjudication",
        "owner": "arifOS",
        "expects": "P3-5 scar recall surfaces scars into the judge/seal output",
    },
    {
        "link": "governed_event_record",
        "name": "Every governed act is recorded",
        "owner": "arifOS",
        "expects": "governed_events row per governed act, with actor + verdict",
    },
    {
        "link": "consequence_measured",
        "name": "The record carries a consequence measurement",
        "owner": "arifOS",
        "expects": "measurement_G / measurement_C_dark populated (not zero)",
    },
    {
        "link": "failure_class_identified",
        "name": "The detection names a failure CLASS",
        "owner": "arifOS",
        "expects": "sesat_code identifies a failure type, not a verdict echo",
    },
    {
        "link": "policy_emitted",
        "name": "Receipt becomes a policy that names its enforcement surface",
        "owner": "arifFlow",
        "expects": "POST /scar_policies returns policies with enforcement_ref + enforcement_surface",
    },
    {
        "link": "policy_enforced",
        "name": "The named enforcement surface actually consumes it",
        "owner": "arifOS + A-FORGE",
        "expects": "a judged act changes because the policy was recalled",
    },
]


def _err(msg: str) -> str:
    return f"ERROR: {msg}"


def read_scar_store(path: str) -> dict[str, Any]:
    out: dict[str, Any] = {"path": path, "status": "ABSENT", "scars": [], "count": 0}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return out
    except Exception as exc:  # noqa: BLE001
        out["status"] = f"UNREADABLE ({exc.__class__.__name__})"
        return out
    if isinstance(data, list):
        out["scars"] = [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "severity": s.get("severity"),
                "sealed_date": s.get("sealed_date"),
                "has_constraint": bool(s.get("constraint")),
            }
            for s in data
            if isinstance(s, dict)
        ]
        out["count"] = len(out["scars"])
        out["status"] = "LIVE" if out["count"] else "EMPTY"
    else:
        out["status"] = "UNEXPECTED_SHAPE"
    return out


def read_governed_events(db_path: str) -> dict[str, Any]:
    out: dict[str, Any] = {"path": db_path, "status": "ABSENT"}
    if not os.path.exists(db_path):
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except Exception as exc:  # noqa: BLE001
        out["status"] = f"UNREADABLE ({exc.__class__.__name__})"
        return out
    try:
        cur = conn.cursor()
        row = cur.execute(
            "select count(*), count(distinct actor_id), max(timestamp) from governed_events"
        ).fetchone()
        total, actors, last_ts = (row[0], row[1], row[2]) if row else (0, 0, None)

        detected = cur.execute(
            "select count(*) from governed_events where sesat_detected=1"
        ).fetchone()[0]
        measured = cur.execute(
            "select count(*) from governed_events where measurement_G>0 or measurement_C_dark>0"
        ).fetchone()[0]
        measured_g = cur.execute(
            "select count(*) from governed_events where measurement_G>0"
        ).fetchone()[0]
        measured_c = cur.execute(
            "select count(*) from governed_events where measurement_C_dark>0"
        ).fetchone()[0]

        codes = cur.execute(
            "select sesat_code, count(*) from governed_events "
            "where sesat_detected=1 group by 1 order by 2 desc"
        ).fetchall()
        code_rows = cur.execute(
            "select sesat_code, substr(timestamp,1,10) d, count(*) from governed_events "
            "where sesat_detected=1 group by 1,2"
        ).fetchall()

        verdicts = cur.execute(
            "select governed_verdict, count(*) from governed_events group by 1 order by 2 desc"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        out["status"] = f"UNREADABLE ({exc.__class__.__name__}: {exc})"
        return out
    finally:
        conn.close()

    # ── Recurrence proxy: does the SAME recorded code keep coming back? ──────
    by_code_days: dict[str, set[str]] = defaultdict(set)
    by_code_n: Counter = Counter()
    for code, day, n in code_rows:
        by_code_days[code or "(empty)"].add(day)
        by_code_n[code or "(empty)"] += n
    recurrence = {
        code: {
            "occurrences": n,
            "distinct_days": len(by_code_days[code]),
            "recurring_days": len(by_code_days[code]) > 1,
        }
        for code, n in by_code_n.items()
    }

    # A "failure class" must name a failure TYPE. A code that merely echoes the
    # verdict plus two zeros names nothing: it is the detector describing itself.
    def _is_failure_class(code: str) -> bool:
        if not code or code == "(empty)":
            return False
        head = code.split(":")[0].strip()
        return head not in {"HOLD", "SEAL", "VOID", "SABAR", "PARTIAL", "PROVISIONAL"}

    classes = {c: v for c, v in recurrence.items() if _is_failure_class(c)}

    out.update(
        {
            "status": "LIVE",
            "rows_total": total,
            "distinct_actors": actors,
            "last_event_utc": last_ts,
            "detection_events": detected,
            "measured_events": measured,
            "measured_g": measured_g,
            "measured_c_dark": measured_c,
            "measurement_coverage_pct": round(100.0 * measured / total, 3) if total else None,
            "verdict_mix": {str(v): int(n) for v, n in verdicts},
            "detection_codes": {str(c): int(n) for c, n in codes},
            "recurrence": recurrence,
            "failure_classes": classes,
            "failure_class_count": len(classes),
        }
    )
    return out


def _post(url: str, payload: dict[str, Any] | None = None) -> Any:
    body = json.dumps(payload or {}).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read().decode())


def _get(url: str) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read().decode())


def read_ariflow(base: str) -> dict[str, Any]:
    out: dict[str, Any] = {"base": base, "status": "ABSENT"}
    try:
        health = _get(f"{base}/health")
    except Exception as exc:  # noqa: BLE001
        out["status"] = f"UNREACHABLE ({exc.__class__.__name__})"
        return out
    out["status"] = "LIVE"
    out["health_verdict"] = health.get("verdict") if isinstance(health, dict) else None

    for name, path in (
        ("policies", "/scar_policies"),
        ("gov_events", "/gov_events"),
        ("fq_graph", "/fq_graph"),
    ):
        try:
            out[name] = _post(f"{base}{path}")
        except Exception as exc:  # noqa: BLE001
            out[name] = {"error": f"{exc.__class__.__name__}: {exc}"}

    policies = out.get("policies")
    if isinstance(policies, dict):
        pols = policies.get("policies") or []
        out["policy_count"] = len(pols)
        out["policies_with_enforcement_surface"] = sum(
            1 for p in pols if isinstance(p, dict) and p.get("enforcement_surface")
        )
        out["policy_scar_ids"] = sorted(
            {p.get("scar_id") for p in pols if isinstance(p, dict) and p.get("scar_id")}
        )

    fq = out.get("fq_graph")
    if isinstance(fq, dict):
        out["fq_graph_summary"] = {
            k: fq.get(k)
            for k in (
                "receipts_scanned",
                "beliefs_born",
                "beliefs_superseded",
                "supersession_events",
                "governance_events",
                "policies_emitted",
                "invoices_received",
            )
            if k in fq
        }
    return out


def build_chain(
    scar: dict[str, Any], events: dict[str, Any], flow: dict[str, Any]
) -> list[dict[str, Any]]:
    """Assemble the chain with a MEASURED status per link."""
    chain: list[dict[str, Any]] = []

    def add(link: str, status: str, evidence: str) -> None:
        spec = next(s for s in CHAIN_SPEC if s["link"] == link)
        chain.append({**spec, "status": status, "evidence": evidence})

    # 1 — scar store
    if scar["status"] == "LIVE":
        add(
            "scar_store",
            "LIVE",
            f"{scar['count']} scars at {scar['path']} "
            f"(ids: {', '.join(str(s.get('id')) for s in scar['scars'])})",
        )
    else:
        add("scar_store", scar["status"], f"no readable scar store at {scar['path']}")

    # 2 — judge scar recall (code path present in the kernel source tree)
    judge_src = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "arifosmcp",
        "runtime",
        "tools.py",
    )
    recall_present = (
        os.path.exists(judge_src)
        and "P3-5_SCAR_JURISPRUDENCE"
        in open(judge_src, "r", encoding="utf-8", errors="ignore").read()
    )
    add(
        "judge_scar_recall",
        "LIVE" if recall_present else "ABSENT",
        "P3-5_SCAR_JURISPRUDENCE recall path in arifosmcp/runtime/tools.py"
        if recall_present
        else "no P3-5 scar recall marker found in arifosmcp/runtime/tools.py",
    )

    # 3 — governed act recorded
    if events.get("status") == "LIVE":
        add(
            "governed_event_record",
            "LIVE",
            f"{events['rows_total']} governed_events rows, {events['distinct_actors']} actors, "
            f"last {events['last_event_utc']}",
        )
    else:
        add("governed_event_record", events.get("status", "ABSENT"), "no governed_events store")

    # 4 — consequence measured
    if events.get("status") == "LIVE":
        cov = events["measurement_coverage_pct"] or 0.0
        if cov >= 50.0:
            status = "LIVE"
        elif cov > 0.0:
            status = "PARTIAL"
        else:
            status = "ABSENT"
        add(
            "consequence_measured",
            status,
            f"{events['measured_events']}/{events['rows_total']} rows carry a measurement "
            f"({cov}% of the store)",
        )
    else:
        add("consequence_measured", "UNKNOWN", "governed_events store unavailable")

    # 5 — failure class named
    if events.get("status") == "LIVE":
        n_classes = events["failure_class_count"]
        top = next(iter(events["detection_codes"].items()), ("(none)", 0))
        add(
            "failure_class_identified",
            "LIVE" if n_classes > 0 else "ABSENT",
            f"{n_classes} non-verdict failure classes among {len(events['detection_codes'])} "
            f"detection codes (most frequent: {top[0]} x{top[1]})",
        )
    else:
        add("failure_class_identified", "UNKNOWN", "governed_events store unavailable")

    # 6 — policy emitted with an enforcement surface
    if flow.get("status") == "LIVE":
        n = flow.get("policy_count", 0)
        withsurf = flow.get("policies_with_enforcement_surface", 0)
        add(
            "policy_emitted",
            "LIVE" if n else "ABSENT",
            f"{n} policies from POST /scar_policies, {withsurf} naming an enforcement_surface",
        )
    else:
        add("policy_emitted", flow.get("status", "ABSENT"), "arifFlow unreachable")

    # 7 — policy enforced (the decision actually changed)
    # This is the link no surface can currently witness: nothing records
    # "a prior consequence was recalled AND changed this verdict".
    add(
        "policy_enforced",
        "ABSENT",
        "no surface records 'a prior consequence was recalled and changed this verdict'; "
        "the CSI numerator has no signal",
    )
    return chain


def build_csi(events: dict[str, Any], chain: list[dict[str, Any]]) -> dict[str, Any]:
    """CSI with an honest numerator/denominator split."""
    denominator_proxy = None
    if events.get("status") == "LIVE":
        denominator_proxy = events["failure_class_count"]
    enforced = next((c for c in chain if c["link"] == "policy_enforced"), None)
    numerator_observable = bool(enforced and enforced["status"] == "LIVE")
    return {
        "name": "Consequence Survival Index",
        "formula": "(decisions altered by an inherited consequence) / (applicable inherited consequences)",
        "value": None if not numerator_observable else "MEASURED_BY_INSTRUMENT",
        "status": "MEASURED" if numerator_observable else "UNKNOWN",
        "numerator": {
            "value": None,
            "observable": numerator_observable,
            "reason": (
                "no surface records 'a prior consequence was recalled and changed this verdict'"
                if not numerator_observable
                else "policy_enforced link is live"
            ),
        },
        "denominator": {
            "value": denominator_proxy,
            "note": (
                "proxy: number of non-verdict failure classes recorded in governed_events. "
                "The true denominator ('applicable inherited consequences' for a given decision) "
                "is not instrumented."
            ),
        },
        "in_tree_equivalent": (
            "tests/agentic_conformance/metrics.py :: compute_scar_effectiveness"
            "(prevented_repeat_failures, prior_sealed_failure_modes) — identical ratio, "
            "proven only against in-memory mock agents"
        ),
    }


def measure(db_path: str, scar_path: str, flow_base: str) -> dict[str, Any]:
    scar = read_scar_store(scar_path)
    events = read_governed_events(db_path)
    flow = read_ariflow(flow_base)
    chain = build_chain(scar, events, flow)
    return {
        "schema": "arifos.inheritance-measurement/v1",
        "instrument": "scripts/measure_inheritance.py",
        "read_only": True,
        "stores": {"scar_store": scar, "governed_events": events, "ariflow": flow},
        "chain": chain,
        "csi": build_csi(events, chain),
    }


def render_text(m: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("CONSEQUENCE-INHERITANCE CHAIN — measured")
    lines.append("=" * 78)
    for c in m["chain"]:
        lines.append(f"[{c['status']:<7}] {c['link']:<28} owner={c['owner']}")
        lines.append(f"          {c['evidence']}")
    lines.append("")
    ev = m["stores"]["governed_events"]
    if ev.get("status") == "LIVE":
        lines.append(
            f"storage      : {ev['rows_total']} governed_events · "
            f"{ev['distinct_actors']} actors · last {ev['last_event_utc']}"
        )
        lines.append(
            f"measured     : {ev['measured_events']}/{ev['rows_total']} "
            f"({ev['measurement_coverage_pct']}%) carry a consequence measurement"
        )
        lines.append(
            f"failure class: {ev['failure_class_count']} non-verdict class(es) · "
            f"{len(ev['detection_codes'])} distinct detection codes"
        )
        lines.append("recurrence   :")
        for code, v in sorted(ev["recurrence"].items(), key=lambda kv: -kv[1]["occurrences"]):
            lines.append(
                f"  - {code:<24} n={v['occurrences']:<6} days={v['distinct_days']:<4} "
                f"{'RECURRING' if v['recurring_days'] else 'single-day'}"
            )
    else:
        lines.append(f"storage      : {ev.get('status')}")

    fl = m["stores"]["ariflow"]
    if fl.get("status") == "LIVE":
        s = fl.get("fq_graph_summary", {})
        lines.append(
            f"arifFlow     : receipts_scanned={s.get('receipts_scanned')} "
            f"policies_emitted={s.get('policies_emitted')} "
            f"governance_events={s.get('governance_events')} "
            f"invoices_received={s.get('invoices_received')}"
        )
        lines.append(
            f"               active policies={fl.get('policy_count')} "
            f"naming an enforcement surface={fl.get('policies_with_enforcement_surface')}"
        )
    else:
        lines.append(f"arifFlow     : {fl.get('status')}")

    csi = m["csi"]
    lines.append("")
    lines.append(f"CSI  = {csi['formula']}")
    lines.append(f"      status      : {csi['status']}")
    lines.append(f"      numerator   : {csi['numerator']['value']} — {csi['numerator']['reason']}")
    lines.append(
        f"      denominator : {csi['denominator']['value']} (proxy) — {csi['denominator']['note']}"
    )
    lines.append(f"      in-tree eq. : {csi['in_tree_equivalent']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--scar", default=DEFAULT_SCAR)
    ap.add_argument("--ariflow", default=DEFAULT_ARIFLOW)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()

    m = measure(args.db, args.scar, args.ariflow)
    if args.as_json:
        print(json.dumps(m, indent=2, default=str))
    else:
        print(render_text(m))
    return 0


if __name__ == "__main__":
    sys.exit(main())
