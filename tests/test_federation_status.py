from __future__ import annotations

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "federation_health_snapshot.py"
spec = importlib.util.spec_from_file_location("federation_health_snapshot", SCRIPT)
module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(module)


def test_load_registry_reads_components(tmp_path: Path) -> None:
    registry = tmp_path / "organs.yaml"
    registry.write_text(
        """
schema_version: 2
components:
  - id: alpha
    class: CORE
    port: 1234
    interfaces:
      health: /health
  - id: beta
    class: DATA
    port: 5678
""",
        encoding="utf-8",
    )
    data, components = module.load_registry(registry)
    assert data["schema_version"] == 2
    assert [item["id"] for item in components] == ["alpha", "beta"]
    meta = module.registry_metadata(registry, data)
    assert meta["declared_components"] == 2
    assert len(meta["sha256"]) == 64
    assert "/root/" not in json.dumps(meta)


def test_choose_probe_uses_registry_instrument() -> None:
    assert module.choose_probe({"id": "a", "port": 1, "interfaces": {"health": "/health"}}) == (
        "http_health",
        1,
        "/health",
    )
    assert module.choose_probe(
        {"id": "d", "port": 10, "mcp_port": 11, "interfaces": {"health": "/health"}}
    ) == ("http_health", 10, "/health")
    assert module.choose_probe({"id": "b", "port": 2}) == ("tcp_connect", 2, None)
    assert module.choose_probe({"id": "c"}) == ("not_networked", None, None)


def test_extract_health_keeps_named_public_fields_only() -> None:
    payload = {
        "service_health": "green",
        "tools_loaded": 9,
        "secret": "must-not-appear",
        "nested": {"password": "must-not-appear"},
    }
    health = module.extract_health(payload)
    assert health == {"service_health": "green", "tools_loaded": 9}
    assert "secret" not in json.dumps(health)


def test_summarize_and_snapshot_fail_closed_on_unknown() -> None:
    probes = [
        {
            "id": "up",
            "probe": {"method": "http_health", "status": "UP"},
            "health": {},
        },
        {
            "id": "down",
            "probe": {"method": "tcp_connect", "status": "DOWN"},
            "health": {},
        },
        {
            "id": "offline",
            "probe": {"method": "not_networked", "status": "NOT_NETWORKED"},
            "health": {},
        },
    ]
    counts = module.summarize(probes)
    assert counts == {
        "overall_status": "degraded",
        "declared": 3,
        "networked": 2,
        "up": 1,
        "down": 1,
        "unknown": 0,
        "not_networked": 1,
    }
    snapshot = module.build_snapshot(
        {"components": probes, "schema_version": 2},
        [],
        probes,
        "2026-12-11T00:00:00Z",
        Path("/root/AAA/federation/organs.yaml"),
    )
    assert snapshot["schema"] == "arifos.federation-status.v1"
    assert snapshot["counts"]["overall_status"] == "degraded"
    assert "/root/" not in json.dumps(snapshot["registry"])
