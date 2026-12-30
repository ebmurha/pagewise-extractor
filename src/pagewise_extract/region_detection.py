"""Balanced gutter detection in bounded raster ink masks."""

from __future__ import annotations

MIN_PANEL_LENGTH = 160


def _has_material(ink) -> bool:
    # Require distributed marks, rather than a global density floor or a lone rule.
    rows = ink.sum(axis=1)
    columns = ink.sum(axis=0)
    active_columns = (columns >= 3).nonzero()[0]
    return (ink.sum() >= max(120, ink.size * 0.0015)
            and (rows >= 3).sum() >= max(12, ink.shape[0] * 0.025)
            and active_columns.size >= 24
            and active_columns[-1] - active_columns[0] >= ink.shape[1] * 0.15)


def _separated(left, right) -> bool:
    """Require evidence of independently placed content across the gutter."""
    import numpy as np

    support = [side.sum(axis=1) >= max(3, side.shape[1] * 0.016) for side in (left, right)]
    # Treat raster jitter from the same baseline as aligned text.
    size = max(3, int(left.shape[0] * 0.003) // 2 * 2 + 1)
    expanded = [np.convolve(row, np.ones(size), mode="same") > 0 for row in support]
    if not all(row.any() for row in support):
        return False
    misses = [float(np.count_nonzero(row & ~other) / np.count_nonzero(row))
              for row, other in ((support[0], expanded[1]), (support[1], expanded[0]))]
    return min(misses) >= 0.12


def _crosses_content(ink, cut: int, *, rule=None) -> bool:
    """Look for shared strokes and close marks along the entire boundary."""
    # Include gaps between glyphs, since a cut can split a word without clipping ink.
    radius = max(5, min(24, round(ink.shape[1] * 0.008)))
    left, right = cut, cut
    if rule is not None:
        # Ignore only the narrow, persistent separator itself.
        while left > cut - radius and rule[left - 1] >= 0.55:
            left -= 1
        while right < cut + radius and rule[right] >= 0.55:
            right += 1
        if left == cut - radius or right == cut + radius:
            return True

    before = ink[:, left - radius:left]
    after = ink[:, right:right + radius]
    shared = before.any(axis=1) & after.any(axis=1)
    # Allow isolated noise, but keep thin continuous strokes intact.
    stroke = before[:, -1] & after[:, 0] & ((before.sum(axis=1) + after.sum(axis=1)) >= 4)
    return bool(stroke.any() or (shared[1:] & shared[:-1]).any())


def _balanced_cuts(ink, count: int, *, legacy: bool = False, require_separation: bool = True):
    import numpy as np

    height, width = ink.shape
    if height < (400 if legacy else MIN_PANEL_LENGTH) or width < max(400, count * MIN_PANEL_LENGTH):
        return None
    middle = ink[int(height * 0.12):int(height * 0.95)]
    density = middle.mean(axis=0)
    window = max(3, int(width * 0.012) // 2 * 2 + 1)
    smoothed = np.convolve(density, np.ones(window) / window, mode="same")
    cuts = []
    for i in range(1, count):
        ideal = round(width * i / count)
        shift = round(width * (0.06 if count == 2 else 0.043))
        low, high = ideal - shift, ideal + shift
        inset = 0 if legacy else window // 2
        start, stop = low + inset, high - inset
        gutter_options = np.flatnonzero(smoothed[start:stop] <= (0.025 if legacy else 0.012)) + start
        rule = low + int(np.argmax(density[low:high]))
        left = density[max(low, rule - max(8, window * 2)):max(low, rule - 3)]
        right = density[min(high, rule + 4):min(high, rule + max(8, window * 2) + 1)]
        neighbors = np.concatenate((left, right))
        neighbor_density = float(np.median(neighbors)) if neighbors.size else 1.0
        if gutter_options.size:
            # Prefer the cleanest gutter. Center ties avoid cutting next to a panel.
            best = smoothed[gutter_options].min()
            best_options = gutter_options[smoothed[gutter_options] <= best + (0.0 if legacy else 0.001)]
            x = int(best_options[0 if legacy else np.argmin(np.abs(best_options - ideal))])
            if not legacy and _crosses_content(ink, x):
                return None
            cut = (x, 0.65 + (0.025 - float(smoothed[x])) * 4)
        elif density[rule] >= 0.55 and neighbor_density <= 0.08 and count == 2:
            if not legacy and _crosses_content(ink, rule, rule=density):
                return None
            cut = (rule, min(0.99, 0.75 + (density[rule] - neighbor_density) * 0.2))
        else:
            return None
        cuts.append(cut)

    edges = [0, *(x for x, _ in cuts), width]
    panels = []
    for a, b in zip(edges, edges[1:]):
        if b - a < MIN_PANEL_LENGTH:
            return None
        margin = round((b - a) * 0.12)
        panel = middle[:, a + margin:b - margin]
        if not _has_material(panel):
            return None
        panels.append(panel)
    ratios = [float(panel.mean()) for panel in panels]
    balance = min(ratios) / max(ratios)
    if balance < 0.23:
        return None
    if require_separation and (not legacy or min(ratios) < 0.05) and any(
        not _separated(a, b) for a, b in zip(panels, panels[1:])
    ):
        return None
    return tuple(edges), round(min(0.99, min(score for _, score in cuts) + balance * 0.25), 3)


def detect_regions(ink, max_regions: int, *, legacy: bool = False):
    """Return full-coverage boxes, with the original image as the safe fallback."""
    height, width = ink.shape
    full = [(0, 0, width, height)]
    if max_regions == 1:
        return full, None
    if legacy:
        result = _balanced_cuts(ink, 2, legacy=True)
        if result is None:
            return full, None
        edges, confidence = result
        return [(a, 0, b, height) for a, b in zip(edges, edges[1:])], confidence

    # A grid requires independently detectable cuts in both rows and both columns.
    if max_regions == 4:
        grid = _grid(ink)
        if grid is not None:
            return grid
    candidates = []
    for axis, view in enumerate((ink, ink.T)):
        for count in range(2, max_regions + 1):
            result = _balanced_cuts(view, count)
            if result:
                edges, confidence = result
                candidates.append((axis, edges, confidence))
    if not candidates:
        return full, None
    axis, edges, confidence = max(candidates, key=lambda item: len(item[1]))
    tolerance = max(2, (width if axis == 0 else height) * 0.02)
    for other_axis, other, _ in candidates:
        if other_axis != axis or any(min(abs(edge - x) for x in edges) > tolerance for edge in other):
            return full, None
    spans = zip(edges, edges[1:])
    return ([(a, 0, b, height) if axis == 0 else (0, a, width, b) for a, b in spans], confidence)


def _grid(ink):
    height, width = ink.shape
    # Start from the central projection, then require support on each half.
    x_result = _balanced_cuts(ink, 2, require_separation=False)
    y_result = _balanced_cuts(ink.T, 2, require_separation=False)
    if x_result is None or y_result is None:
        return None
    x, y = x_result[0][1], y_result[0][1]
    halves = [(ink[:y], x, width), (ink[y:], x, width),
              (ink[:, :x].T, y, height), (ink[:, x:].T, y, height)]
    scores = []
    for half, expected, size in halves:
        result = _balanced_cuts(half, 2)
        if result is None or abs(result[0][1] - expected) > size * 0.035:
            return None
        scores.append(result[1])
    return [(0, 0, x, y), (x, 0, width, y), (0, y, x, height), (x, y, width, height)], min(scores)
