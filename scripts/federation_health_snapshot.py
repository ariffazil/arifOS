#!/usr/bin/env python3
"""
federation_health_snapshot.py — registry-driven federation status snapshot.

The organ list is read from the canonical registry (organs.yaml), never typed
here. Each declared component is probed with the instrument its registry entry
supports: HTTP /health when an HTTP health path is declared, otherwise a TCP
connect for a declared port. Components without a network port are recorded as
NOT_NETWORKED instead of being guessed.

Usage:
    python scripts/federation_health_snapshot.py \\
        --registry /root/AAA/federation/organs.yaml \\
        --out federation/status.json

    python scripts/federation_health_snapshot.py --format markdown

Exit codes:
    0  snapshot written/printed (probe failures are data, not process errors)
    2  registry missing/unreadable (fail closed; no status is written)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

try:
    import yaml
except ImportError:  # pragma: no cover - dependency is declared in pyproject
    yaml = None

DEFAULT_REGISTRY = Path(os.environ.get("ARIFOS_ORGANS_YAML", "/root/AAA/federation/organs.yaml"))
DEFAULT_OUT = Path("federation/status.json")
SAFE_COMPONENT_FIELDS = (
    "id",
    "class",
    "display_name",
    "role",
    "port",
    "mcp_port",
    "authority_ceiling",
    "public_mcp",
    "public",
)
HEALTH_FIELDS = (
    "status",
    "service_health",
    "version",
    "tools_loaded",
    "tool_count",
    "deployed_commit",
    "mcp_protocol_version",
    "floors_active",
)


def load_registry(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read and validate the canonical organ registry."""
    if yaml is None:
        raise RuntimeError("PyYAML is required to read the organ registry")
    if not path.exists():
        raise FileNotFoundError(f"organ registry missing: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("organ registry root must be a mapping")
    components = data.get("components")
    if not isinstance(components, list):
        raise ValueError("organ registry has no components list")
    for item in components:
        if not isinstance(item, dict) or not item.get("id"):
            raise ValueError("every registry component needs an id")
    return data, components


def registry_metadata(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    """Public-safe registry provenance; never expose host paths or keys."""
    raw = path.read_bytes()
    return {
        "source": "AAA/federation/organs.yaml",
        "file": path.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "schema_version": data.get("schema_version"),
        "generated": data.get("generated"),
        "declared_components": len(data.get("components") or []),
    }


def extract_health(payload: Any) -> dict[str, Any]:
    """Keep only public-safe, named health fields from an HTTP payload."""
    if not isinstance(payload, dict):
        return {}
    return {key: payload[key] for key in HEALTH_FIELDS if key in payload}


def choose_probe(component: dict[str, Any]) -> tuple[str, int | None, str | None]:
    """Return (method, port, health_path) for one registry component.

    A declared HTTP health path belongs to the component's primary ``port``.
    ``mcp_port`` is a transport port, not automatically the health port.
    """
    service_port = component.get("port")
    mcp_port = component.get("mcp_port")
    interfaces = component.get("interfaces") or {}
    health_path = None
    if isinstance(interfaces, dict):
        candidate = interfaces.get("health")
        if isinstance(candidate, str) and candidate.startswith("/"):
            health_path = candidate
    if service_port and health_path:
        return "http_health", int(service_port), health_path
    tcp_port = mcp_port or service_port
    if tcp_port:
        return "tcp_connect", int(tcp_port), None
    return "not_networked", None, None


async def probe_component(
    client: httpx.AsyncClient, component: dict[str, Any], timeout: float
) -> dict[str, Any]:
    method, port, health_path = choose_probe(component)
    base = {
        "id": component.get("id"),
        "class": component.get("class"),
        "display_name": component.get("display_name") or component.get("id"),
        "role": component.get("role"),
        "port": port,
        "mcp_port": component.get("mcp_port"),
        "authority_ceiling": component.get("authority_ceiling"),
        "public_mcp": component.get("public_mcp") or component.get("public"),
        "probe": {"method": method, "status": "UNKNOWN", "latency_ms": None},
        "health": {},
    }
    if method == "not_networked":
        base["probe"]["status"] = "NOT_NETWORKED"
        return base

    if method == "tcp_connect":
        started = datetime.now(UTC)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            latency = (datetime.now(UTC) - started).total_seconds() * 1000
            base["probe"].update(
                {"status": "UP", "latency_ms": round(latency, 2), "http_status": None}
            )
        except Exception as exc:
            base["probe"].update(
                {
                    "status": "DOWN",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        return base

    url = f"http://127.0.0.1:{port}{health_path}"
    started = datetime.now(UTC)
    try:
        response = await client.get(url, timeout=timeout)
        latency = (datetime.now(UTC) - started).total_seconds() * 1000
        try:
            payload = response.json()
        except Exception:
            payload = None
        base["probe"].update(
            {
                "status": "UP" if response.status_code == 200 else "DOWN",
                "http_status": response.status_code,
                "latency_ms": round(latency, 2),
            }
        )
        base["health"] = extract_health(payload)
        if response.status_code != 200:
            base["probe"]["error"] = f"HTTP {response.status_code}"
    except Exception as exc:
        base["probe"].update({"status": "DOWN", "error": f"{type(exc).__name__}: {exc}"})
    return base


def summarize(probes: list[dict[str, Any]]) -> dict[str, Any]:
    networked = [p for p in probes if p["probe"]["method"] != "not_networked"]
    up = [p for p in networked if p["probe"]["status"] == "UP"]
    down = [p for p in networked if p["probe"]["status"] == "DOWN"]
    unknown = [p for p in networked if p["probe"]["status"] == "UNKNOWN"]
    not_networked = [p for p in probes if p["probe"]["method"] == "not_networked"]
    if networked and len(up) == len(networked):
        overall = "healthy"
    elif up:
        overall = "degraded"
    elif networked:
        overall = "critical"
    else:
        overall = "unknown"
    return {
        "overall_status": overall,
        "declared": len(probes),
        "networked": len(networked),
        "up": len(up),
        "down": len(down),
        "unknown": len(unknown),
        "not_networked": len(not_networked),
    }


def build_snapshot(
    registry: dict[str, Any],
    components: list[dict[str, Any]],
    probes: list[dict[str, Any]],
    generated_at: str,
    registry_path: Path,
) -> dict[str, Any]:
    return {
        "schema": "arifos.federation-status.v1",
        "generated_at_utc": generated_at,
        "registry": registry_metadata(registry_path, registry),
        "counts": summarize(probes),
        "components": sorted(probes, key=lambda item: str(item.get("id") or "")),
    }


def to_markdown(snapshot: dict[str, Any]) -> str:
    counts = snapshot["counts"]
    lines = [
        "# Federation Status",
        "",
        f"Generated: {snapshot['generated_at_utc']}",
        f"Registry: `{snapshot['registry']['file']}` "
        f"(sha256 `{snapshot['registry']['sha256'][:12]}…`)",
        f"Overall: **{counts['overall_status']}** "
        f"({counts['up']}/{counts['networked']} networked components up)",
        "",
        "| Component | Class | Port | Probe | Health |",
        "|---|---|---:|---|---|",
    ]
    for item in snapshot["components"]:
        health = item.get("health") or {}
        health_text = (
            health.get("service_health")
            or health.get("status")
            or ("UNKNOWN" if item["probe"]["method"] != "not_networked" else "n/a")
        )
        lines.append(
            f"| {item['id']} | {item.get('class') or '-'} | "
            f"{item.get('port') or '-'} | {item['probe']['status']} | {health_text} |"
        )
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_legacy_receipt(snapshot: dict[str, Any]) -> None:
    """Keep the old --save behavior for existing callers."""
    path = Path("/root/.agent-workbench/vault999.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "federation_health_snapshot",
                    "snapshot_id": snapshot["generated_at_utc"],
                    "timestamp": snapshot["generated_at_utc"],
                    "overall_status": snapshot["counts"]["overall_status"],
                    "organs_healthy": snapshot["counts"]["up"],
                    "organs_total": snapshot["counts"]["networked"],
                },
                ensure_ascii=False,
            )
            + "\n"
        )


async def run(args: argparse.Namespace) -> int:
    try:
        registry, components = load_registry(args.registry)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    timeout = args.timeout
    async with httpx.AsyncClient() as client:
        probes = await asyncio.gather(
            *[probe_component(client, component, timeout) for component in components]
        )
    generated_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    snapshot = build_snapshot(registry, components, list(probes), generated_at, args.registry)
    text = json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

    if args.out:
        atomic_write(args.out, text)
        print(f"wrote {args.out} ({len(components)} components)")
    if args.format == "json" and not args.out:
        print(text, end="")
    elif args.format == "markdown":
        print(to_markdown(snapshot), end="")
    if args.save:
        save_legacy_receipt(snapshot)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Registry-driven federation status")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--save", action="store_true")
    parser.add_argument(
        "--default-out",
        action="store_true",
        help="write federation/status.json even without an explicit --out",
    )
    args = parser.parse_args()
    if args.default_out and args.out is None:
        args.out = DEFAULT_OUT
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
