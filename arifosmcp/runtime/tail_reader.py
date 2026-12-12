"""Read the last N lines of a file WITHOUT reading the whole file.

Why this exists (measured 2026-12-13, KVM8): the F11 AUDIT floor reads the
arifFlow receipt ledger tail with
    Path(p).read_text(errors="replace").splitlines()[-200:]
on a file that had grown to 197.9 MB / 170,593 lines. That cost 2.68 s of
read + 0.52 s of splitlines on EVERY /api/status request, and the endpoint's
only consumer (hermes-self-model.py, timeout 6 s) failed on every call.

This helper reads backwards from the end of the file in chunks and stops as
soon as N newlines have been seen. Measured on the same ledger: 3.450 s -> 0.003 s,
with byte-identical output.

Contract preserved: same last-N logical lines, same order, same decode-error
behaviour (errors="replace"), and a partial leading line is dropped exactly as
splitlines()[-N:] would drop it.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

__all__ = ["tail_lines"]


def tail_lines(path: str | os.PathLike[str], n: int = 200, *, chunk: int = 1 << 20) -> List[str]:
    """Return the last ``n`` lines of ``path``.

    Reads at most ``chunk`` bytes per iteration from the END of the file and
    stops as soon as ``n`` newlines have been seen. Returns [] for a missing
    or empty file.
    """
    if n <= 0:
        return []
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []

    buf = b""
    offset = size
    with p.open("rb") as fh:
        while offset > 0 and buf.count(b"\n") <= n:
            read_size = min(chunk, offset)
            offset -= read_size
            fh.seek(offset)
            buf = fh.read(read_size) + buf
    text = buf.decode("utf-8", "replace")
    lines = text.splitlines()
    # A leading partial line (the file was cut mid-line) is not a complete line.
    if offset > 0 and lines:
        lines = lines[1:]
    return lines[-n:]
