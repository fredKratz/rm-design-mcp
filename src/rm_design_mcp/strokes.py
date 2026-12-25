"""Geometry shared by the diagram and annotation writers: text, boxes, dashes.

A polyline is a list of (x, y) tuples; each one becomes a single pen stroke.
"""

from __future__ import annotations

import math
import unicodedata
from functools import lru_cache

from HersheyFonts import HersheyFonts

Polyline = list[tuple[float, float]]

LINE_SPACING = 1.6
DB_ELLIPSE = 0.11  # radius of a database's lid, as a share of its height
_CAP, _BASE = -12, 9  # Hershey units; y already grows downwards
_REPLACEMENTS = str.maketrans(
    {
        "→": "->", "←": "<-", "↔": "<->", "⇒": "=>", "–": "-", "—": "-", "…": "...",
        "‘": "'", "’": "'", "“": '"', "”": '"', "•": "*", "×": "x", "≤": "<=", "≥": ">=",
        "\u00a0": " ", "\t": " ",
    }
)  # fmt: skip


@lru_cache(maxsize=1)
def _glyphs() -> dict:
    font = HersheyFonts()
    font.load_default_font("futural")
    return font.all_glyphs


def to_ascii(text: str) -> str:
    """The stroke font is ASCII only; approximate the rest instead of dropping it."""
    out = []
    for ch in unicodedata.normalize("NFKD", text.translate(_REPLACEMENTS)):
        if unicodedata.combining(ch):
            continue
        out.append(ch if ch == "\n" or ch in _glyphs() else "?")
    return "".join(out)


def _line_width(line: str, size: float) -> float:
    return sum(_glyphs()[ch].char_width for ch in line) * size / (_BASE - _CAP)


def text_size(text: str, size: float) -> tuple[float, float]:
    """Width and height of text whose capitals are `size` tall."""
    lines = to_ascii(text).split("\n")
    return (
        max(_line_width(line, size) for line in lines),
        size + (len(lines) - 1) * size * LINE_SPACING,
    )


def text_strokes(text: str, x: float, y: float, size: float, center: bool = False) -> list[Polyline]:
    """Strokes for text with its top-left at (x, y), or its centre if `center`."""
    scale = size / (_BASE - _CAP)
    width, height = text_size(text, size)
    if center:
        y -= height / 2
    out: list[Polyline] = []
    for row, line in enumerate(to_ascii(text).split("\n")):
        pen_x = x - _line_width(line, size) / 2 if center else x
        top = y + row * size * LINE_SPACING
        for ch in line:
            glyph = _glyphs()[ch]
            for stroke in glyph.strokes:
                points = [
                    (pen_x + (px - glyph.left_offset) * scale, top + (py - _CAP) * scale)
                    for px, py in stroke
                ]
                if len(points) == 1:
                    points.append((points[0][0] + 0.5, points[0][1]))
                if points:
                    out.append(points)
            pen_x += glyph.char_width * scale
    return out


def wrap_text(text: str, size: float, max_width: float) -> str:
    lines = []
    for paragraph in to_ascii(text).split("\n"):
        current = ""
        for word in paragraph.split():
            candidate = f"{current} {word}".strip()
            if current and _line_width(candidate, size) > max_width:
                lines.append(current)
                current = word
            else:
                current = candidate
            while _line_width(current, size) > max_width and len(current) > 1:
                cut = len(current) - 1
                while cut > 1 and _line_width(current[:cut], size) > max_width:
                    cut -= 1
                lines.append(current[:cut])
                current = current[cut:]
        lines.append(current)
    return "\n".join(lines)


def densify(points: Polyline, step: float = 18.0) -> Polyline:
    """Add points along long segments so the eraser and Lasso have ink to grab."""
    out = [points[0]]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        n = max(1, math.ceil(math.hypot(x1 - x0, y1 - y0) / step))
        out += [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(1, n + 1)]
    return out


def dash(points: Polyline, on: float = 16.0, off: float = 12.0) -> list[Polyline]:
    """Split a polyline into dashes."""
    out: list[Polyline] = []
    drawing, left, current = True, on, [points[0]]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        length = math.hypot(x1 - x0, y1 - y0)
        done = 0.0
        while length - done > left:
            done += left
            t = done / length
            point = (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
            if drawing:
                out.append(current + [point])
            drawing = not drawing
            left = on if drawing else off
            current = [point]
        left -= length - done
        if drawing and length > done:
            current.append((x1, y1))
    if drawing and len(current) > 1:
        out.append(current)
    return out


def rect(x: float, y: float, w: float, h: float) -> Polyline:
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]


def _arc(cx, cy, rx, ry, start, end, steps=8) -> Polyline:
    angles = [math.radians(start + (end - start) * i / steps) for i in range(steps + 1)]
    return [(cx + rx * math.cos(a), cy + ry * math.sin(a)) for a in angles]


def node_outline(shape: str, x: float, y: float, w: float, h: float) -> list[Polyline]:
    if shape in ("round", "stadium"):
        r = h / 2 if shape == "stadium" else min(h, w) * 0.28
        path = (
            _arc(x + w - r, y + r, r, r, -90, 0)
            + _arc(x + w - r, y + h - r, r, r, 0, 90)
            + _arc(x + r, y + h - r, r, r, 90, 180)
            + _arc(x + r, y + r, r, r, 180, 270)
        )
        return [densify(path + path[:1])]
    if shape == "diamond":
        cx, cy = x + w / 2, y + h / 2
        return [densify([(cx, y), (x + w, cy), (cx, y + h), (x, cy), (cx, y)])]
    if shape == "db":
        ry = h * DB_ELLIPSE
        cx = x + w / 2
        body = (
            [(x, y + ry)]
            + _arc(cx, y + h - ry, w / 2, ry, 180, 0, 20)
            + _arc(cx, y + ry, w / 2, ry, 0, -180, 20)
        )
        return [densify(body), _arc(cx, y + ry, w / 2, ry, 180, 0, 20)]
    return [densify(rect(x, y, w, h))]


def arrowhead(points: Polyline, size: float) -> Polyline:
    """An open V at the end of a line, aimed along its last stretch."""
    tip = points[-1]
    tail = next(
        (p for p in reversed(points) if math.hypot(p[0] - tip[0], p[1] - tip[1]) >= size * 0.8),
        points[0],
    )
    angle = math.atan2(tip[1] - tail[1], tip[0] - tail[0])
    wings = [
        (tip[0] - size * math.cos(angle + d), tip[1] - size * math.sin(angle + d))
        for d in (0.45, -0.45)
    ]
    return [wings[0], tip, wings[1]]
