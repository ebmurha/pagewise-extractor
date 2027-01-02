"""Structural checks for standalone Huffman-coded DCT JPEG streams."""

from __future__ import annotations

import re
from struct import unpack_from

_FRAME_MARKERS = (0xC0, 0xC1, 0xC2)
_SCAN_MARKER = re.compile(rb"\xff+[^\xff]")


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Read dimensions after checking the frame, scans and end of the stream."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    view = memoryview(data)
    pos = 2
    frame = None
    initialized = set()
    has_quantization = has_huffman = False
    restart_interval = 0
    for _ in range(4096):
        if pos + 1 >= len(data) or data[pos] != 0xFF:
            return None
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            return None
        marker = data[pos]
        if marker == 0xD9:
            if pos + 1 == len(data) and frame and initialized == frame[1]:
                return frame[0]
            return None
        if pos + 2 >= len(data):
            return None
        length = unpack_from(">H", data, pos + 1)[0]
        end = pos + 1 + length
        if length < 2 or end >= len(data):
            return None
        segment = view[pos + 3:end]
        if marker in _FRAME_MARKERS:
            if frame is not None:
                return None
            frame = _frame_header(segment)
            if frame is None:
                return None
            progressive = marker == 0xC2
        elif marker == 0xDA:
            if frame is None or not (has_quantization and has_huffman):
                return None
            first_components = _scan_header(segment, frame[1], initialized, progressive)
            if first_components is None:
                return None
            initialized.update(first_components)
            end = _scan_end(data, end, restart_interval)
            if end is None:
                return None
        elif marker == 0xDB:
            has_quantization = True
        elif marker == 0xC4:
            has_huffman = True
        elif marker == 0xDD and length == 4:
            restart_interval = unpack_from(">H", segment)[0]
        elif not (0xE0 <= marker <= 0xEF or marker == 0xFE):
            return None
        pos = end
    return None


def _frame_header(segment):
    if len(segment) < 6:
        return None
    precision, height, width, count = unpack_from(">BHHB", segment)
    if precision != 8 or not width or not height or count not in (1, 3, 4) or len(segment) != 6 + 3 * count:
        return None
    components = set(segment[6::3])
    if len(components) != count or any(
        not (1 <= sample >> 4 <= 4 and 1 <= sample & 0xF <= 4) or table > 3
        for sample, table in zip(segment[7::3], segment[8::3])
    ):
        return None
    return (width, height), components


def _scan_header(segment, components, initialized, progressive):
    if len(segment) < 4:
        return None
    count = segment[0]
    if not 1 <= count <= len(components) or len(segment) != 4 + 2 * count:
        return None
    selected = set(segment[1:-3:2])
    if (len(selected) != count or not selected <= components
            or any(table >> 4 > 3 or table & 0xF > 3 for table in segment[2:-3:2])):
        return None
    start, end, approximation = segment[-3:]
    if not progressive:
        return selected if (start, end, approximation) == (0, 63, 0) and not selected & initialized else None

    high, low = approximation >> 4, approximation & 0xF
    if (not 0 <= start <= end <= 63 or (start == 0 and end != 0) or (start > 0 and count != 1)
            or max(high, low) > 13 or (high and high != low + 1)):
        return None
    if start == 0 and high == 0:
        return selected if not selected & initialized else None
    return set() if selected <= initialized else None


def _scan_end(data: bytes, start: int, restart_interval: int) -> int | None:
    """Skip entropy bytes and return the next non-restart marker offset."""
    cursor, restart, stuffed = start, 0, False
    for match in _SCAN_MARKER.finditer(data, start):
        marker = data[match.end() - 1]
        if marker == 0:
            stuffed = True
        elif 0xD0 <= marker <= 0xD7:
            if not restart_interval or marker != 0xD0 + restart or not (stuffed or match.start() > cursor):
                return None
            restart = (restart + 1) % 8
            stuffed = False
        else:
            return match.start() if stuffed or match.start() > cursor else None
        cursor = match.end()
    return None
