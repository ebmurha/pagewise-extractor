"""Validation for optional provider layout and table evidence."""

from __future__ import annotations

import math
from dataclasses import replace
from json import JSONEncoder

from .config import IDENTIFIER
from .exceptions import ProviderError
from .models import LayoutArtifact

MAX_STRUCTURED_BYTES = 16 * 1024 * 1024
MAX_ARTIFACTS = 10_000
MAX_CELLS = 100_000
_ENCODER = JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class StructuredBudget:
    def __init__(self, text=""):
        self.remaining = MAX_STRUCTURED_BYTES
        self.consume(text)
        self.cells = 0

    def consume(self, value):
        try:
            for chunk in _ENCODER.iterencode(value):
                if len(chunk) > self.remaining:
                    raise ValueError
                self.remaining -= len(chunk.encode("utf-8"))
                if self.remaining < 0:
                    raise ValueError
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ProviderError("Invalid or oversized structured output.") from None


def _finite(value):
    return type(value) in (int, float) and -1e9 <= value <= 1e9 and math.isfinite(value)


def _box(value, size=None):
    if (not isinstance(value, (tuple, list)) or len(value) != 4 or not all(map(_finite, value))):
        raise ProviderError("Invalid layout geometry.")
    left, top, right, bottom = value
    if (left > right or top > bottom
            or (size is not None and not (0 <= left <= right <= size[0] and 0 <= top <= bottom <= size[1]))):
        raise ProviderError("Layout geometry is outside its physical page.")
    return tuple(value)


def _primitive(value, depth=0):
    if depth > 8:
        raise ProviderError("Layout metadata is nested too deeply.")
    if isinstance(value, dict) and len(value) <= 128:
        if any(not isinstance(key, str) or len(key) > 128 for key in value):
            raise ProviderError("Invalid layout metadata keys.")
        return {key: _primitive(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (tuple, list)) and len(value) <= MAX_CELLS:
        return [_primitive(item, depth + 1) for item in value]
    if (type(value) in (bool, str) or value is None or _finite(value)):
        return value
    raise ProviderError("Layout metadata must contain bounded JSON values.")


def _table(artifact, meta, size, budget):
    cells = meta.get("cells")
    if cells is None:
        return
    rows, columns = meta.get("row_count"), meta.get("column_count")
    if (artifact.kind != "table" or not isinstance(cells, list)
            or type(rows) is not int or type(columns) is not int or rows <= 0 or columns <= 0
            or rows * columns > MAX_CELLS or not cells or len(cells) > MAX_CELLS - budget.cells):
        raise ProviderError("Invalid table dimensions or cell count.")
    budget.cells += len(cells)
    occupied = set()
    for cell in cells:
        if not isinstance(cell, dict):
            raise ProviderError("Invalid table cell.")
        a, b = cell.get("row_start"), cell.get("row_end")
        c, d = cell.get("column_start"), cell.get("column_end")
        if (any(type(edge) is not int for edge in (a, b, c, d))
                or not (0 <= a < b <= rows and 0 <= c < d <= columns)
                or not isinstance(cell.get("text"), str)
                or any(type(cell.get(flag)) is not bool for flag in ("row_header", "column_header", "row_section"))):
            raise ProviderError("Invalid table cell spans or content.")
        if cell.get("bbox") is not None:
            _box(cell["bbox"], size)
        if (b - a) * (d - c) > rows * columns - len(occupied):
            raise ProviderError("Table cell spans overlap.")
        for row in range(a, b):
            for column in range(c, d):
                key = row * columns + column
                if key in occupied:
                    raise ProviderError("Table cell spans overlap.")
                occupied.add(key)
        if artifact.rows and (b - a != 1 or d - c != 1 or cell["text"] != artifact.rows[a][c]):
            raise ProviderError("Table rows do not match the source cells.")
    if artifact.rows and len(occupied) != rows * columns:
        raise ProviderError("Table rows do not match the source cells.")


def normalize_layout(artifacts, refs, text, *, structured):
    if not isinstance(artifacts, (list, tuple)) or len(artifacts) > MAX_ARTIFACTS:
        raise ProviderError("Invalid or oversized layout artifact list.")
    if not artifacts:
        if structured:
            StructuredBudget(text)
        return []
    pages = {ref.page_number for ref in refs}
    budget = StructuredBudget(text)
    normalized = []
    identities = set()
    row_values = 0
    for artifact in artifacts:
        if (not isinstance(artifact, LayoutArtifact) or not isinstance(artifact.kind, str)
                or not IDENTIFIER.fullmatch(artifact.kind)
                or type(artifact.page_number) is not int or artifact.page_number < 1
                or (pages and artifact.page_number not in pages)
                or (not pages and artifact.page_number != 1)
                or (artifact.text is not None and not isinstance(artifact.text, str))
                or not isinstance(artifact.rows, list) or len(artifact.rows) > MAX_CELLS
                or not isinstance(artifact.metadata, dict)):
            raise ProviderError("Invalid layout artifact or physical page reference.")
        for row in artifact.rows:
            if not isinstance(row, list) or len(row) > MAX_CELLS - row_values or not all(isinstance(v, str) for v in row):
                raise ProviderError("Invalid table row projection.")
            row_values += len(row)
        meta = _primitive(artifact.metadata)
        size = meta.get("page_size")
        if size is not None and (not isinstance(size, list) or len(size) != 2 or not all(
            _finite(value) and value > 0 for value in size
        )):
            raise ProviderError("Invalid layout page dimensions.")
        item_id, order = meta.get("item_id"), meta.get("order")
        if "in_page_text" in meta and (type(meta["in_page_text"]) is not bool or item_id is None):
            raise ProviderError("Invalid layout text coverage evidence.")
        if item_id is not None or order is not None:
            if (not isinstance(item_id, str) or not item_id or len(item_id) > 128
                    or not item_id.isprintable() or item_id in identities
                    or type(order) is not int or not 1 <= order <= MAX_ARTIFACTS):
                raise ProviderError("Invalid layout item identity or order.")
            identities.add(item_id)
        bbox = _box(artifact.bbox, size) if artifact.bbox is not None else None
        if meta.get("coordinate_space") == "pdf_page_points_top_left":
            locations = meta.get("provenance")
            if not isinstance(locations, list) or not 1 <= len(locations) <= 32:
                raise ProviderError("Invalid PDF layout provenance.")
            for location in locations:
                span = location.get("charspan") if isinstance(location, dict) else None
                if (not isinstance(span, list) or len(span) != 2 or any(type(edge) is not int for edge in span)
                        or not 0 <= span[0] <= span[1] <= MAX_STRUCTURED_BYTES):
                    raise ProviderError("Invalid PDF layout provenance offsets.")
                if location.get("bbox") is not None:
                    _box(location["bbox"], size)
        if meta.get("cells") is not None and artifact.rows and (
            len(artifact.rows) != meta.get("row_count")
            or any(len(row) != meta.get("column_count") for row in artifact.rows)
        ):
            raise ProviderError("Invalid table row projection.")
        item = replace(artifact, bbox=bbox, rows=[row.copy() for row in artifact.rows], metadata=meta)
        _table(item, meta, size, budget)
        budget.consume({"kind": item.kind, "page_number": item.page_number, "bbox": bbox,
                        "text": item.text, "rows": item.rows, "metadata": meta})
        normalized.append(item)
    return normalized
