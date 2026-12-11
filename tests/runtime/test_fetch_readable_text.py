"""Readable-text gate for arif_observe(mode="fetch") — F13 2026-12-11.

A fetch is ingested only when it yields READABLE TEXT. The gate is not a
length check: fetch_url decodes every body as text, so a PNG came back as a
long non-empty string and was reported ingested=true / claim_state=OBS
(measured 2026-12-11 23:05 MYT). PNG is therefore the negative control.

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from arifosmcp.runtime.reality_handlers import (
    EMPTY_CONTENT,
    FETCH_FAILED,
    NON_TEXT,
    extract_readable_text,
)
from arifosmcp.runtime.reality_models import FetchResult
from arifosmcp.runtime.tools import _fetch_readable_payload

# 1x1 transparent PNG: real signature, real compressed IDAT.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
# What fetch_url makes of a binary body: decoded as text, invalid bytes replaced.
PNG_AS_TEXT = PNG.decode("utf-8", errors="replace")
BINARY_AS_TEXT = (bytes(range(256)) * 64).decode("utf-8", errors="replace")

SEVEN_NAMES = ["Aina", "Baki", "Chandra", "Daud", "Esha", "Farid", "Gita"]
README = "# Organ roster\n\n" + "\n".join(f"{n} — warga" for n in SEVEN_NAMES) + "\n"

HTML_PAGE = """<!DOCTYPE html>
<html><head><title>Roster</title>
<style>body { color: red; }</style>
<script>var hidden = "SCRIPT_MUST_NOT_APPEAR";</script></head>
<body>
<nav>Menu</nav>
<h1>Organ&nbsp;roster</h1>
<p>First   paragraph   with
<a href="/x">a link</a> &amp; an entity.</p>
<script>tail_script_must_not_appear()</script>
</body></html>
"""


# ── 1. the gate itself ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("image/png", PNG_AS_TEXT),  # declared image
        (None, PNG_AS_TEXT),  # server sent no type: the body decides
        ("text/html", PNG_AS_TEXT),  # server lied: the body decides
        ("image/png", "looks like text but is declared binary"),
        ("application/pdf", "%PDF-1.7 declared pdf"),
        ("application/zip", "PK\x03\x04" + "z" * 40),
        (None, BINARY_AS_TEXT),
        ("application/octet-stream", BINARY_AS_TEXT),
    ],
)
def test_binary_and_images_are_non_text(content_type, body):
    assert extract_readable_text(body, content_type) == ("", NON_TEXT)


def test_png_is_non_text_even_when_long():
    """Length is not the gate: 200 KB of decoded PNG is still NON_TEXT."""
    text, reason = extract_readable_text(PNG_AS_TEXT * 4000, None)
    assert reason == NON_TEXT and text == ""


def test_readme_is_readable_and_keeps_all_seven_names():
    text, reason = extract_readable_text(README, "text/plain; charset=utf-8")
    assert reason is None
    for name in SEVEN_NAMES:
        assert name in text


def test_readme_labelled_octet_stream_still_reads():
    """Servers label raw .md as octet-stream; a clean body must still pass."""
    text, reason = extract_readable_text(README, "application/octet-stream")
    assert reason is None and all(name in text for name in SEVEN_NAMES)


def test_html_comes_back_as_text_not_markup():
    text, reason = extract_readable_text(HTML_PAGE, "text/html; charset=utf-8")
    assert reason is None
    assert "<" not in text and ">" not in text
    assert "SCRIPT_MUST_NOT_APPEAR" not in text
    assert "tail_script_must_not_appear" not in text
    assert "color: red" not in text
    assert "Organ roster" in text  # &nbsp; decoded
    assert "a link & an entity." in text  # &amp; decoded
    assert "\n" not in text and "  " not in text  # whitespace collapsed


def test_script_only_page_is_empty_content():
    shell = "<html><head><script>boot()</script></head><body></body></html>"
    assert extract_readable_text(shell, "text/html") == ("", EMPTY_CONTENT)


def test_empty_and_whitespace_bodies_are_empty_content():
    assert extract_readable_text("", "text/plain") == ("", EMPTY_CONTENT)
    assert extract_readable_text(None, "text/plain") == ("", EMPTY_CONTENT)
    assert extract_readable_text("  \n\t ", "text/html") == ("", EMPTY_CONTENT)


def test_json_feed_is_readable_text():
    body = '{"organs": ["a", "b"], "alive": true}'
    text, reason = extract_readable_text(body, "application/json")
    assert reason is None and text == body


def test_misdecoded_accents_are_not_mistaken_for_binary():
    """A windows-1252 page decoded as UTF-8 is full of U+FFFD. That is a
    charset problem, not a binary body: readable text must survive."""
    text, reason = extract_readable_text("caf\uFFFD r\uFFFDsum\uFFFD of the organ", None)
    assert reason is None and text.startswith("caf")


# ── 2. the fetch path that agents actually call ─────────────────────────────


def _fetched(body: str, content_type: str, status_code: int = 200, error: str | None = None):
    return FetchResult(
        url="https://example.com/x",
        status_code=status_code,
        content_type=content_type,
        content_length=len(body),
        raw_content=body,
        error_message=error,
    )


def _patched_handler(result=None, side_effect=None):
    fake = MagicMock()
    fake.fetch_url = AsyncMock(return_value=result, side_effect=side_effect)
    return patch("arifosmcp.runtime.reality_handlers.handler", fake)


def test_fetch_png_answers_not_ingested_unknown_non_text():
    with _patched_handler(_fetched(PNG_AS_TEXT, "image/png")):
        out = _fetch_readable_payload("https://example.com/logo.png")
    assert out["ingested"] is False
    assert out["claim_state"] == "UNKNOWN"
    assert out["reason"] == NON_TEXT
    assert out["verdict"] == "SABAR"
    assert out["description"] == ""
    assert out["source"] == "none"


def test_fetch_untyped_png_is_still_refused():
    with _patched_handler(_fetched(PNG_AS_TEXT, None)):
        out = _fetch_readable_payload("https://example.com/logo")
    assert out["ingested"] is False and out["reason"] == NON_TEXT


def test_fetch_readme_is_ingested_with_seven_names():
    with _patched_handler(_fetched(README, "text/plain; charset=utf-8")):
        out = _fetch_readable_payload("https://example.com/README.md")
    assert out["ingested"] is True
    assert out["claim_state"] == "OBS"
    assert out["source"] == "text_extract"
    assert out["reason"] is None and out["verdict"] == "SEAL"
    for name in SEVEN_NAMES:
        assert name in out["description"]


def test_fetch_html_returns_extracted_text():
    with _patched_handler(_fetched(HTML_PAGE, "text/html; charset=utf-8")):
        out = _fetch_readable_payload("https://example.com/page")
    assert out["ingested"] is True
    assert "<" not in out["description"]
    assert "SCRIPT_MUST_NOT_APPEAR" not in out["description"]
    assert "Organ roster" in out["description"]


def test_fetch_non_200_is_fetch_failed():
    with _patched_handler(_fetched("", "text/html", status_code=404, error="HTTP 404")):
        out = _fetch_readable_payload("https://example.com/missing")
    assert out["ingested"] is False and out["reason"] == FETCH_FAILED
    assert out["http_status"] == 404 and out["claim_state"] == "UNKNOWN"


def test_fetch_transport_error_is_fetch_failed():
    with _patched_handler(side_effect=TimeoutError("read timed out")):
        out = _fetch_readable_payload("https://example.com/slow")
    assert out["ingested"] is False and out["reason"] == FETCH_FAILED


def test_fetch_empty_body_is_empty_content():
    with _patched_handler(_fetched("", "text/html")):
        out = _fetch_readable_payload("https://example.com/blank")
    assert out["ingested"] is False and out["reason"] == EMPTY_CONTENT


def test_every_refusal_never_claims_a_state_it_did_not_observe():
    """The invariant the whole gate exists for: no ingested=false may carry OBS."""
    for body, ctype, status in [
        (PNG_AS_TEXT, "image/png", 200),
        (BINARY_AS_TEXT, None, 200),
        ("", "text/plain", 200),
        ("x", "text/html", 503),
    ]:
        with _patched_handler(_fetched(body, ctype, status_code=status)):
            out = _fetch_readable_payload("https://example.com/any")
        assert out["ingested"] is False, (ctype, status)
        assert out["claim_state"] == "UNKNOWN", (ctype, status)
        assert out["description"] == "", (ctype, status)
