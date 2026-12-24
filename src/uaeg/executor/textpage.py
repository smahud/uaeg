"""Paging of raw command output as UTF-8 text."""

from __future__ import annotations


def _complete_length(data: bytes) -> int:
    """Length of ``data`` without a trailing, still incomplete UTF-8 char."""
    for back in range(1, min(3, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue  # continuation byte - keep looking for the lead byte
        need = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
        return len(data) - back if need > back else len(data)
    return len(data)


def decode_page(data: bytes, limit: int, more_expected: bool) -> tuple[str, int]:
    """Decode one page of a byte stream; returns ``(text, bytes_consumed)``.

    A multi-byte character cut by the page end is left for the next page
    (previously BOTH pages rendered it as U+FFFD, corrupting non-ASCII
    output). It is only held back while more bytes can still arrive and the
    cursor keeps advancing: a page limit smaller than one character is
    decoded as-is instead of stalling the reader forever.
    """
    used = len(data)
    if more_expected:
        used = _complete_length(data)
        if used == 0 and len(data) >= limit:
            used = len(data)
    return data[:used].decode("utf-8", errors="replace"), used
