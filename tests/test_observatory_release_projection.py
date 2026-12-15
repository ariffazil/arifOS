import importlib.util
import json
from pathlib import Path


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "publish_federation_edges.py"
spec = importlib.util.spec_from_file_location("publish_federation_edges", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_release_projection_uses_live_health_and_repo_heads(tmp_path):
    health = {
        "software_release": {
            "source_commit": "44b4dc3",
            "built_commit": "44b4dc3",
            "deployed_commit": "44b4dc3",
            "drift": False,
        }
    }
    heads = {
        "arif_fazil_origin_main": "d873002",
        "wealth_live_commit": "a09307f",
        "aaa_live_commit": "e8da5b0",
        "chron_head_commit": "c1f9809",
    }

    projection = module.build_release_projection(
        health, heads, generated_at="2026-12-12T23:30:00Z"
    )

    assert projection == {
        "surface": "arifos",
        "generated_at": "2026-12-12T23:30:00Z",
        "arif_fazil_origin_main": "d873002",
        "arifos_live_commit": "44b4dc3",
        "wealth_live_commit": "a09307f",
        "aaa_live_commit": "e8da5b0",
        "chron_head_commit": "c1f9809",
        "status": "LIVE_PROJECTED",
    }

    target = tmp_path / "release.json"
    module.write_release_projection(target, projection)
    assert json.loads(target.read_text()) == projection
    assert not list(tmp_path.glob("*.tmp"))


def test_release_projection_marks_drift_instead_of_claiming_live():
    health = {
        "software_release": {
            "source_commit": "44b4dc3",
            "built_commit": "34cde73",
            "deployed_commit": "34cde73",
            "drift": True,
        }
    }

    projection = module.build_release_projection(health, {}, generated_at="now")

    assert projection["arifos_live_commit"] == "44b4dc3"
    assert projection["status"] == "DRIFT_PROJECTED"
    assert projection["arif_fazil_origin_main"] == "UNKNOWN"
    assert projection["wealth_live_commit"] == "UNKNOWN"
    assert projection["aaa_live_commit"] == "UNKNOWN"
    assert projection["chron_head_commit"] == "UNKNOWN"
