"""Regression test: generated public llms.txt must not leak internal topology."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGETS = [
    REPO / "llms.txt",
    REPO / "static" / "llms.txt",
    REPO / "arifosmcp" / "static" / "llms.txt",
    REPO / "arifosmcp" / "sites" / "llms.txt",
    REPO / "arifosmcp" / "sites" / "developer" / "llms.txt",
]
FORBIDDEN = (
    "127.0.0.1",
    "internal_only",
    "intentionally returns 401",
)


def _load_generator():
    path = REPO / "scripts" / "generate_tool_manifest.py"
    spec = importlib.util.spec_from_file_location("generate_tool_manifest", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generated_llms_txt_has_no_internal_leaks() -> None:
    mod = _load_generator()
    txt = mod.generate_llms_txt()
    for needle in FORBIDDEN:
        assert needle not in txt, f"generate_llms_txt() leaked {needle!r}"
    assert "tools.json: public read-only tool catalog (HTTP 200)" in txt


def test_committed_llms_txt_targets_have_no_internal_leaks() -> None:
    for path in TARGETS:
        assert path.is_file(), f"missing {path}"
        body = path.read_text(encoding="utf-8")
        for needle in FORBIDDEN:
            assert needle not in body, f"{path.relative_to(REPO)} leaked {needle!r}"
