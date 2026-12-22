import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "publish_federation_edges.py"
spec = importlib.util.spec_from_file_location("publish_federation_edges", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_missing_or_inconsistent_release_identity_is_not_live():
    unknown = module.build_release_projection({}, {}, generated_at="fixture")
    assert unknown["status"] == "UNKNOWN_PROJECTED"

    inconsistent = module.build_release_projection(
        {
            "software_release": {
                "source_commit": "aaaaaaa",
                "built_commit": "bbbbbbb",
                "deployed_commit": "bbbbbbb",
                "drift": False,
            }
        },
        {},
        generated_at="fixture",
    )
    assert inconsistent["status"] == "DRIFT_PROJECTED"

    healthy_missing_heads = module.build_release_projection(
        {
            "software_release": {
                "source_commit": "aaaaaaa",
                "built_commit": "aaaaaaa",
                "deployed_commit": "aaaaaaa",
                "drift": False,
            }
        },
        {},
        generated_at="fixture",
    )
    assert healthy_missing_heads["status"] == "UNKNOWN_PROJECTED"


def test_invalid_payload_aborts_before_any_file_changes(tmp_path):
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    release = tmp_path / "release.json"
    for path in (first, second, release):
        path.write_text(json.dumps({"old": True}))

    items = [
        (first, {"federation_edges": {"new": 1}}),
        (second, {"wrong": "schema"}),
        (release, module.build_release_projection({}, {}, generated_at="new")),
    ]
    with pytest.raises(ValueError):
        module.write_publication_set(items)

    assert json.loads(first.read_text()) == {"old": True}
    assert json.loads(second.read_text()) == {"old": True}
    assert json.loads(release.read_text()) == {"old": True}


def test_replace_failure_rolls_back_every_target(tmp_path, monkeypatch):
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    release = tmp_path / "release.json"
    for path in (first, second, release):
        path.write_text(json.dumps({"old": True}))

    items = [
        (first, {"federation_edges": {"new": 1}}),
        (second, {"federation_edges": {"new": 2}}),
        (release, module.build_release_projection({}, {}, generated_at="new")),
    ]
    real_replace = module.os.replace
    calls = 0

    def fail_on_second_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", fail_on_second_replace)
    with pytest.raises(OSError, match="simulated"):
        module.write_publication_set(items)

    assert json.loads(first.read_text()) == {"old": True}
    assert json.loads(second.read_text()) == {"old": True}
    assert json.loads(release.read_text()) == {"old": True}


def test_enrichment_preserves_drift_and_marks_45_minutes_stale():
    card = {
        "capabilities": {
            "matrix": [
                {"name": "untested", "tested": False, "age_seconds": 3000},
                {"name": "tested", "tested": True, "age_seconds": 3000},
            ]
        },
        "runtime_identity": {
            "drift": {
                "overall": "DRIFT",
                "workspace_dirty": True,
                "build_vs_deployed": "DRIFT",
            }
        },
    }

    module.enrich_card(card, {})

    assert card["runtime_identity"]["drift"] == {
        "overall": "DRIFT",
        "workspace_dirty": True,
        "build_vs_deployed": "DRIFT",
    }
    matrix = card["capabilities"]["matrix"]
    assert [row["freshness_verdict"] for row in matrix] == ["STALE", "STALE"]
    assert [row["stale"] for row in matrix] == [True, True]
    assert card["capabilities"]["tested_within_freshness_window_count"] == 0
    assert card["capabilities"]["recorded_test_count"] == 1
    assert card["capabilities"]["freshness_window_seconds"] == 2700
    receipts = card["receipt_namespaces"]
    assert receipts["canonical_receipt_entry_count"]["value"] is None
    assert receipts["canonical_chain_head_seq"]["value"] is None
    assert receipts["legacy_unlinked_count"]["value"] is None
    assert receipts["legacy_vault_loaded_count"]["total"] is None


def test_build_public_state_rolls_back_partial_write(tmp_path, monkeypatch):
    script = SCRIPT.with_name("build_public_state.py")
    spec = importlib.util.spec_from_file_location("build_public_state", script)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    first = tmp_path / "runtime.json"
    second = tmp_path / "webroot.json"
    third = tmp_path / "wellknown.json"
    for path in (first, second, third):
        path.write_text(json.dumps({"old": True}))
    monkeypatch.setattr(builder, "OUT_RUNTIME", first)
    monkeypatch.setattr(builder, "OUT_WEBROOT", second)
    monkeypatch.setattr(builder, "OUT_WEBROOT_WELLKNOWN", third)
    real_replace = builder.os.replace
    calls = 0

    def fail_on_second_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated builder failure")
        real_replace(src, dst)

    monkeypatch.setattr(builder.os, "replace", fail_on_second_replace)
    with pytest.raises(OSError, match="simulated builder failure"):
        builder.write_public_state({"schema": "new"})

    assert json.loads(first.read_text()) == {"old": True}
    assert json.loads(second.read_text()) == {"old": True}
    assert json.loads(third.read_text()) == {"old": True}


def test_main_health_failure_marks_release_unknown_without_touching_cards(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"federation_edges": {"edges": []}}))
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    release = tmp_path / "release.json"
    for path in (first, second):
        path.write_text(json.dumps({"schema_version": "arifos.public-state.v1", "old": True}))
    release.write_text(json.dumps({"old": True}))
    monkeypatch.setattr(module, "SNAPSHOT", snapshot)
    monkeypatch.setattr(module, "TARGETS", (first, second))
    monkeypatch.setattr(module, "RELEASE_JSON", release)

    def fail_health():
        raise OSError("simulated health outage")

    monkeypatch.setattr(module, "_live_health", fail_health)
    with pytest.raises(OSError, match="simulated health outage"):
        module.main()

    assert json.loads(first.read_text()) == {"schema_version": "arifos.public-state.v1", "old": True}
    assert json.loads(second.read_text()) == {"schema_version": "arifos.public-state.v1", "old": True}
    projection = json.loads(release.read_text())
    assert projection["status"] == "UNKNOWN_PROJECTED"
    assert projection["arifos_live_commit"] == "UNKNOWN"
    assert projection["generated_at"] != "2026-12-12T20:00:00Z"


def test_findings_do_not_fabricate_f008_or_crash_without_capabilities():
    card = {"findings": {"items": [{"id": "F-008", "status": "OPEN"}]}}

    module.enrich_card(card, {})

    assert card["capabilities"]["matrix"] == []
    assert all(
        item.get("id") != "F-008"
        for item in card["findings"]["contradiction_register"]
    )
