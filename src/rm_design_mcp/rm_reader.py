"""Read .rm pages: PNG rendering, diff against the pushed layout, free space."""

from __future__ import annotations

import io
import logging
import math
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Any

import cairosvg
from rmc.exporters.svg import SCALE, build_anchor_pos, get_anchor, get_bounding_box, tree_to_svg
from rmc.exporters.writing_tools import RM_PALETTE
from rmscene import CrdtId, SceneTree, read_blocks
from rmscene import scene_items as si
from rmscene.scene_stream import SceneGroupItemBlock, UnreadableBlock, build_tree

from .rm_writer import AI_LAYER, PAGE_X, PAGE_Y, is_generated, live_group_items

_logger = logging.getLogger(__name__)

Box = tuple[float, float, float, float]  # x, y, w, h

TOLERANCE = 2.5
NEAR = 60.0
CLUSTER_GAP = 45.0
_MAX_PNG_SIDE = 3000
_ERASERS = (si.Pen.ERASER, si.Pen.ERASER_AREA)


@dataclass
class Stroke:
    id: CrdtId
    points: list[tuple[float, float]]
    ai_layer: bool
    generated: bool


@dataclass
class Page:
    tree: SceneTree
    strokes: list[Stroke]
    unreadable_blocks: int = 0


def load_page(data: bytes | None) -> Page:
    """Parse a page. None means the tablet has not stored any ink for it yet."""
    tree = SceneTree()
    if data is None:
        return Page(tree, [])
    blocks = list(read_blocks(io.BytesIO(data)))
    live = {id(b) for b in live_group_items(blocks)}
    build_tree(
        tree, [b for b in blocks if not isinstance(b, SceneGroupItemBlock) or id(b) in live]
    )
    anchors = build_anchor_pos(tree.root_text)
    found: list[Stroke] = []

    def walk(group: si.Group, dx: float, dy: float, ai: bool) -> None:
        for item in group.children.sequence_items():
            value = item.value
            if isinstance(value, si.Group):
                ax, ay = get_anchor(value, anchors)
                walk(value, dx + ax, dy + ay, ai or value.label.value == AI_LAYER)
            elif isinstance(value, si.Line) and value.points and value.tool not in _ERASERS:
                points = [(p.x + dx, p.y + dy) for p in value.points]
                found.append(Stroke(item.item_id, points, ai, is_generated(value)))

    walk(tree.root, 0.0, 0.0, False)
    return Page(tree, found, sum(isinstance(b, UnreadableBlock) for b in blocks))


# --------------------------------------------------------------------------
# Rendering


def _printable(group: si.Group) -> si.Group:
    """Copy a tree with colours rmc has no palette entry for swapped for ones it has."""
    children = type(group.children)()
    for item in group.children.sequence_items():
        value = item.value
        if isinstance(value, si.Group):
            value = _printable(value)
        elif isinstance(value, si.Line) and value.color not in RM_PALETTE:
            value = replace(value, color=si.PenColor.YELLOW)
        children.add(replace(item, value=value))
    return replace(group, children=children)


def render_png(page: Page) -> tuple[bytes, dict[str, float]]:
    """Render to PNG, with the numbers needed to map pixels back to page units."""
    tree = SceneTree()
    tree.root = _printable(page.tree.root)
    tree.root_text = page.tree.root_text
    svg = io.StringIO()
    tree_to_svg(tree, svg)
    x0, x1, y0, y1 = get_bounding_box(tree.root, build_anchor_pos(tree.root_text))
    scale = min(1.0, _MAX_PNG_SIDE / max(x1 - x0 + 1, y1 - y0 + 1))
    png = cairosvg.svg2png(
        bytestring=svg.getvalue().encode(), background_color="white", scale=scale / SCALE
    )
    return png, {"origin_x": x0, "origin_y": y0, "pixels_per_unit": scale}


# --------------------------------------------------------------------------
# Geometry


def _bbox(points: list[tuple[float, float]]) -> Box:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def _union(boxes: list[Box]) -> Box:
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    return x0, y0, x1 - x0, y1 - y0


def _box_gap(a: Box, b: Box) -> float:
    dx = max(a[0] - b[0] - b[2], b[0] - a[0] - a[2], 0)
    dy = max(a[1] - b[1] - b[3], b[1] - a[1] - a[3], 0)
    return math.hypot(dx, dy)


def _path(points: list[tuple[float, float]], step: float = 8.0):
    """Points along a stroke, close enough together for hit testing."""
    yield points[0]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        n = max(1, math.ceil(math.hypot(x1 - x0, y1 - y0) / step))
        for i in range(1, n + 1):
            yield x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n


def _encloses(points: list[tuple[float, float]], box: Box) -> bool:
    """Whether a roughly closed stroke goes around the middle of a box."""
    _, _, w, h = _bbox(points)
    gap = math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1])
    if len(points) < 4 or w < box[2] * 0.6 or h < box[3] * 0.6 or gap > 0.35 * math.hypot(w, h):
        return False
    cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
    inside = False
    for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1]):
        if (y0 > cy) != (y1 > cy) and cx < (x1 - x0) * (cy - y0) / (y1 - y0) + x0:
            inside = not inside
    return inside


def _rounded(box: Box) -> list[float]:
    return [round(v, 1) for v in box]


# --------------------------------------------------------------------------
# Diff


def _same_shape(a: list, b: list, dx: float, dy: float) -> bool:
    return len(a) == len(b) and all(
        abs(p[0] + dx - q[0]) <= TOLERANCE and abs(p[1] + dy - q[1]) <= TOLERANCE
        for p, q in zip(a, b)
    )


def _match(items: list[dict], current: list[Stroke]) -> tuple[list[dict], list[Stroke]]:
    """Find what became of each pushed item. Returns the results and unclaimed strokes.

    Strokes are matched by shape rather than id, because a Lasso move may
    re-create them under new ids. A move only counts when at least half of the
    item's missing strokes agree on a single offset; letters repeat, so a lone
    match says little.
    """
    by_length: dict[int, list[Stroke]] = defaultdict(list)
    for stroke in current:
        by_length[len(stroke.points)].append(stroke)
    claimed: set[int] = set()

    def take(points: list, dx: float, dy: float, prefer: list[int]) -> Stroke | None:
        hits = [
            s
            for s in by_length[len(points)]
            if id(s) not in claimed and _same_shape(points, s.points, dx, dy)
        ]
        if not hits:
            return None
        hit = next((s for s in hits if [s.id.part1, s.id.part2] == prefer), hits[0])
        claimed.add(id(hit))
        return hit

    missing = [[s for s in item["strokes"] if not take(s["points"], 0, 0, s["id"])] for item in items]

    results = []
    for item, gone in zip(items, missing):
        total, lost = len(item["strokes"]), len(gone)
        result: dict[str, Any] = {"item": item, "change": None, "bbox": tuple(item["bbox"])}
        results.append(result)
        if not lost:
            continue
        votes: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        for stroke in gone:
            points = stroke["points"]
            for s in by_length[len(points)]:
                dx, dy = s.points[0][0] - points[0][0], s.points[0][1] - points[0][1]
                if id(s) not in claimed and _same_shape(points, s.points, dx, dy):
                    votes[round(dx / 4), round(dy / 4)].append((dx, dy))
        best: list[Stroke] = []
        offset = (0.0, 0.0)
        for bucket in sorted(votes.values(), key=len, reverse=True)[:5]:
            dx = sum(v[0] for v in bucket) / len(bucket)
            dy = sum(v[1] for v in bucket) / len(bucket)
            hits = [s for g in gone if (s := take(g["points"], dx, dy, g["id"]))]
            claimed.difference_update(id(s) for s in hits)
            if len(hits) > len(best):
                best, offset = hits, (dx, dy)
        if best and len(best) >= lost / 2 and lost >= total / 2:
            claimed.update(id(s) for s in best)
            x, y, w, h = item["bbox"]
            result["change"] = "moved"
            result["moved_by"] = [round(offset[0], 1), round(offset[1], 1)]
            result["bbox"] = (x + offset[0], y + offset[1], w, h)
            lost -= len(best)
        elif lost >= total * 0.8:
            result["change"] = "deleted"
        else:
            result["change"] = "partially_erased"
        result["remaining"] = round(1 - lost / total, 2)
    return results, [s for s in current if id(s) not in claimed]


def _clusters(strokes: list[Stroke]) -> list[tuple[Box, list[Stroke]]]:
    groups: list[tuple[Box, list[Stroke]]] = []
    for stroke in strokes:
        box, members = _bbox(stroke.points), [stroke]
        while touching := [g for g in groups if _box_gap(g[0], box) <= CLUSTER_GAP]:
            groups = [g for g in groups if g not in touching]
            box = _union([box, *(g[0] for g in touching)])
            members += [s for g in touching for s in g[1]]
        groups.append((box, members))
    return groups


def spatial_diff(page: Page, layout: dict[str, Any] | None) -> dict[str, Any]:
    """Compare the page's non-AI ink with the layout recorded at the last push."""
    ink = [s for s in page.strokes if not s.ai_layer]
    kinds_of_item = [layout.get(k, []) if layout else [] for k in ("nodes", "edges", "groups")]
    results, new = _match([item for items in kinds_of_item for item in items], ink)
    nodes, edges, groups = (
        [results.pop(0) for _ in items] for items in kinds_of_item
    )

    near: dict[str, dict[str, Any]] = {}
    attached: set[int] = set()
    for result in nodes:
        if result["change"] == "deleted":
            continue
        x, y, w, h = box = result["bbox"]
        kinds: dict[str, list[Stroke]] = defaultdict(list)
        for stroke in new:
            if _encloses(stroke.points, box):
                kinds["circled"].append(stroke)
                continue
            distance = min(
                math.hypot(max(x - px, px - x - w, 0), max(y - py, py - y - h, 0))
                for px, py in _path(stroke.points)
            )
            if distance == 0:
                kinds["drawn_over"].append(stroke)
            elif distance <= NEAR:
                kinds["nearby"].append(stroke)
        if kinds:
            touching = [s for group in kinds.values() for s in group]
            attached.update(id(s) for s in touching)
            node = result["item"]
            near[node["id"]] = {
                "label": node["label"],
                "kinds": {kind: len(group) for kind, group in kinds.items()},
                "ink_bbox": _rounded(_union([_bbox(s.points) for s in touching])),
            }

    def changes(entries: list[dict], keys: tuple[str, ...]) -> list[dict]:
        out = []
        for entry in entries:
            if not entry["change"]:
                continue
            row = {key: entry["item"][key] for key in keys}
            row |= {k: entry[k] for k in ("change", "moved_by", "remaining") if k in entry}
            row["original_bbox"] = entry["item"]["bbox"]
            if entry["change"] == "moved":
                row["current_bbox"] = _rounded(entry["bbox"])
            out.append(row)
        return out

    clusters = _clusters([s for s in new if id(s) not in attached])
    return {
        "has_layout": layout is not None,
        "nodes": [
            {"id": r["item"]["id"], "label": r["item"]["label"], "bbox": _rounded(r["bbox"])}
            for r in nodes
            if r["change"] != "deleted"
        ],
        "new_strokes_near": near,
        "other_new_ink": [
            {"bbox": _rounded(box), "stroke_count": len(members)} for box, members in clusters
        ],
        "modified_or_deleted_nodes": changes(nodes, ("id", "label")),
        "modified_or_deleted_edges": changes(edges, ("src", "dst", "label")),
        "modified_or_deleted_groups": changes(groups, ("id", "label")),
        "unreadable_blocks": page.unreadable_blocks,
    }


def has_unsaved_edits(page: Page, layout: dict[str, Any] | None) -> bool:
    """Whether re-rendering would destroy work that did not come from this tool."""
    if any(not s.generated for s in page.strokes):
        return True
    if layout is None:
        return False
    diff = spatial_diff(page, layout)
    return any(diff[f"modified_or_deleted_{kind}"] for kind in ("nodes", "edges", "groups"))


# --------------------------------------------------------------------------
# Free space

_CELL = 26.0
_MARGIN = 26.0


def open_whitespace(page: Page, node_boxes: list[Box], count: int = 3) -> list[list[float]]:
    """The largest non-overlapping empty rectangles, as [x, y, w, h]."""
    left, top = PAGE_X[0] + _MARGIN, PAGE_Y[0] + _MARGIN
    cols = int((PAGE_X[1] - _MARGIN - left) // _CELL)
    rows = int((PAGE_Y[1] - _MARGIN - top) // _CELL)
    used = [[False] * cols for _ in range(rows)]

    def cell(x: float, y: float) -> tuple[int, int]:
        return math.floor((y - top) / _CELL), math.floor((x - left) / _CELL)

    def fill(r0: int, c0: int, r1: int, c1: int) -> None:
        for r in range(max(r0, 0), min(r1, rows - 1) + 1):
            for c in range(max(c0, 0), min(c1, cols - 1) + 1):
                used[r][c] = True

    for stroke in page.strokes:
        for x, y in _path(stroke.points):
            r, c = cell(x, y)
            fill(r, c, r, c)
    for x, y, w, h in node_boxes:  # the inside of a box is not free space
        fill(*cell(x, y), *cell(x + w, y + h))

    out = []
    for _ in range(count):
        best, spot = 0, None
        heights = [0] * cols
        for r in range(rows):
            heights = [0 if used[r][c] else heights[c] + 1 for c in range(cols)]
            stack: list[int] = []
            for c in range(cols + 1):
                height = heights[c] if c < cols else 0
                while stack and heights[stack[-1]] >= height:
                    tall = heights[stack.pop()]
                    start = stack[-1] + 1 if stack else 0
                    if tall * (c - start) > best:
                        best, spot = tall * (c - start), (r - tall + 1, start, r, c - 1)
                stack.append(c)
        if spot is None:
            break
        r0, c0, r1, c1 = spot
        fill(*spot)
        out.append(
            [left + c0 * _CELL, top + r0 * _CELL, (c1 - c0 + 1) * _CELL, (r1 - r0 + 1) * _CELL]
        )
    return out
