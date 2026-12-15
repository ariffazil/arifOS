"""fed.perception.event.v1 conformance for the VISION_ORGAN evidence bridge.

One instrument: VISION_ORGAN/schemas/fed.perception.event.v1.pinned.json (sha256-pinned).
Drift check runs only when the upstream AAA schema is present on the host (local instrument).

The gate must be red-capable: every mutation in test_gate_can_go_red must FAIL validation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG = REPO_ROOT / "VISION_ORGAN"
PINNED = PKG / "schemas" / "fed.perception.event.v1.pinned.json"
EXAMPLE = PKG / "schemas" / "fed-perception-event.example.json"
UPSTREAM = Path("/root/AAA/schemas/fed.perception.event.v1.json")

# Pin recorded 2026-12-14 (sha256 of upstream AAA schema at pin time).
PINNED_SHA256 = "6e52f45cee3867a6c88c52323e59021cd5082a5136a25c004146dc208ba65e04"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _validator() -> Draft202012Validator:
    return Draft202012Validator(_load(PINNED))


def test_pinned_schema_is_the_recorded_instrument() -> None:
    digest = hashlib.sha256(PINNED.read_bytes()).hexdigest()
    assert digest == PINNED_SHA256, "pinned envelope drifted from its recorded pin"


def test_pinned_matches_upstream_when_sibling_present() -> None:
    if not UPSTREAM.exists():
        pytest.skip("upstream AAA schema absent on this host — drift check is a local instrument")
    upstream_digest = hashlib.sha256(UPSTREAM.read_bytes()).hexdigest()
    assert upstream_digest == PINNED_SHA256, (
        "upstream /root/AAA/schemas/fed.perception.event.v1.json drifted from the pin — "
        "re-pin deliberately with review, never silently"
    )


def test_example_event_validates() -> None:
    _validator().validate(_load(EXAMPLE))


def test_schema_declares_evidence_not_truth() -> None:
    schema = _load(PINNED)
    trust = schema["properties"]["trust"]["properties"]
    assert trust["content_is_untrusted"]["const"] is True, (
        "visual content must stay const-untrusted (Level-5 data, never instruction)"
    )
    epistemic = schema["properties"]["observations"]["items"]["properties"]["epistemic"]["enum"]
    assert set(epistemic) == {"CLAIM", "PLAUSIBLE", "HYPOTHESIS", "ESTIMATE", "UNKNOWN"}, (
        "no epistemic state may smuggle 'truth' into an observation"
    )


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda e: e["trust"].update(content_is_untrusted=False), "trust flip"),
        (lambda e: e["observations"].clear(), "empty observations"),
        (lambda e: e["observations"][0].update(epistemic="TRUTH"), "epistemic truth smuggle"),
        (lambda e: e["source"].update(organ="NOT_AN_ORGAN"), "organ outside enum"),
        (lambda e: e.pop("provenance"), "missing provenance"),
        (lambda e: e["observations"][0].pop("confidence"), "observation without confidence"),
    ],
)
def test_gate_can_go_red(mutate, reason: str) -> None:
    event = _load(EXAMPLE)
    mutate(event)
    with pytest.raises(jsonschema.ValidationError):
        _validator().validate(event)
